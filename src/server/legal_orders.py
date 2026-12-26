"""Phase-aware legal-order enumeration for a power's units.

Pure module: no FastAPI, no DB, no ``game_service`` import. It takes a
``MapData`` + ``GameState`` (+ a power name) and returns plain data — a dict
of JSON-serializable values — so it is directly unit-testable without a
running server or database, and so any caller (the HTTP routes, the
Telegram bot, a future DAIDE surface) gets the same answer.

Enumerating moves from map topology alone, ignoring ``state.phase_type``,
would offer movement orders for dislodged units in a retreat phase (which fail
validation) and movement orders in an adjustment phase too — which
*pass* validation and then get silently dropped by the adjustment
adjudicator, waiving a player's build with no error anywhere. This module
enumerates the right order shapes per phase:

- **MOVEMENT** — hold / move / support-hold / support-move / convoy, per unit
  actually on the board for ``power``, plus moves by convoy (``VIA``, into a
  neighbour too: the only way to ask for a foreign convoy, DATC 6.G.7) and the
  convoys carrying them along each chain of fleet-held seas (``_convoy_shores``).
- **RETREAT** — retreat / disband, per ``DislodgedUnit`` belonging to
  ``power``. Retreat destinations are read from the already-computed
  ``DislodgedUnit.retreats`` (see ``engine.adjudicator.retreats.
  compute_retreat_options``) — retreat legality is not recomputed here.
- **ADJUSTMENT** — build/waive or disband, computed from the same
  ``centers - units`` delta the adjustment adjudicator uses
  (``engine.adjudicator.adjustments.adjudicate_adjustments``). Build
  candidates are generated and filtered by
  ``engine.orders.validation.legal_builds`` (which wraps the existing,
  unmodified ``_validate_build``) rather than re-deriving home-centre /
  ownership / occupancy / coast rules here.

Every order string is produced via ``engine.orders.parser.format_order``
with an explicit ``kind_by_province`` override for every unit involved in
that particular order. This matters: without it, ``format_order`` infers the
"A"/"F" letter from coast presence alone, so a fleet at a non-split-coast
province (Brest, London, ...) would print as "A". Passing the real kind for
every province named in the order keeps every emitted string truthful.
"""

from __future__ import annotations

from typing import Any

from engine.game import Game
from engine.adjudicator.movement import convoy_route_possible
from engine.map_loader import MapData
from engine.orders.parser import format_order
from engine.orders.validation import legal_builds
from engine.types import (
    Convoy,
    Disband,
    DislodgedUnit,
    GameState,
    GameStatus,
    Hold,
    Location,
    Move,
    PhaseType,
    ProvinceType,
    Retreat,
    SupportHold,
    SupportMove,
    Unit,
    UnitKind,
)

__all__ = ["adjustments_owed", "legal_orders_for_power", "powers_with_orders_to_give"]


def legal_orders_for_power(map: MapData, state: GameState, power: str) -> dict[str, Any]:
    """All legal order strings for ``power``'s units in the current phase.

    Returns::

        {
          "phase": "W1901A",
          "phase_type": "ADJUSTMENT",
          "power": "FRANCE",
          "eliminated": false,
          "units": [{"kind": "F", "location": "STP/SC", "province": "STP", "coast": "SC"}],
          "orders_by_unit": {"F STP/SC": ["F STP/SC H", "F STP/SC - BOT", ...]},
          "orders": [...],                       # flat, deduplicated, sorted
          # RETREAT units also carry "attacker_origin": the province the dislodging
          # attacker moved from, or null when it came by convoy.
          "adjustment": {"delta": 2, "action": "build", "slots": 2,
                         "centers": 6, "units": 4},  # ADJUSTMENT only
        }

    Every key of ``orders_by_unit`` is exactly ``f"{kind} {location}"`` (coast
    included), and every string in that bucket starts with that key. ``WAIVE``
    is not unit-specific and so appears only in the flat ``orders`` list, not
    under any ``orders_by_unit`` key, and only when the power has a legal
    build: one owed builds with no free home centre gets an empty menu.
    """
    power = power.upper()
    out: dict[str, Any] = {
        "phase": state.phase_name,
        "phase_type": state.phase_type.value,
        "power": power,
        # Out of the game (conceded or conquered): the clients say so instead of
        # "nothing to order". Never true once the game has ended.
        "eliminated": state.status is not GameStatus.COMPLETED
        and power in Game(map=map, state=state).eliminated_powers(),
    }

    flat: list[str]
    if state.status is GameStatus.COMPLETED:
        # A finished game takes no orders (every write is refused with 409).
        out["units"] = []
        orders_by_unit, flat = {}, []
    elif state.phase_type is PhaseType.MOVEMENT:
        units = sorted(state.units_of(power), key=_unit_key)
        orders_by_unit, flat = _movement_orders(map, state, power, units)
        out["units"] = [_unit_info(u.kind, u.location) for u in units]
    elif state.phase_type is PhaseType.RETREAT:
        dus = sorted(
            (du for du in state.dislodged if du.power == power),
            key=lambda du: _loc_key(du.location),
        )
        orders_by_unit, flat = _retreat_orders(power, dus)
        # Where the dislodging attack came from (None: it came by convoy), so a client
        # can say what happened to the unit.
        out["units"] = [{**_unit_info(du.kind, du.location), "attacker_origin": du.attacker_origin} for du in dus]
    else:
        units = sorted(state.units_of(power), key=_unit_key)
        orders_by_unit, flat, adjustment = _adjustment_orders(map, state, power)
        out["units"] = [_unit_info(u.kind, u.location) for u in units]
        out["adjustment"] = adjustment

    out["orders_by_unit"] = {k: sorted(set(v)) for k, v in orders_by_unit.items()}
    out["orders"] = sorted(set(flat))
    return out


def powers_with_orders_to_give(map: MapData, state: GameState) -> frozenset[str]:
    """The powers that have at least one decision to make in the current phase.

    This is what "everyone has submitted" should mean, and it is phase-shaped:

    - **MOVEMENT** -- every power with a unit on the board.
    - **RETREAT** -- only powers with a dislodged unit that has somewhere to
      go (``DislodgedUnit.retreats``, as ``compute_retreat_options`` computed
      it). Everyone else has nothing to order, so a status report that lists
      them as "waiting on" (or a ``require_all`` gate that blocks on them) is
      simply wrong. A unit with no retreat can only disband, which the
      adjudicator does for it anyway -- the retreat-phase twin of a build that
      can only be waived.
    - **ADJUSTMENT** -- powers that must disband, plus powers entitled to
      build that actually have a legal build available. A power whose
      ``centers - units`` delta is zero has nothing to do; one that is owed a
      build but has no vacant owned home centre can only waive, which the
      adjudicator does for it anyway.

    A COMPLETED game returns the empty set whatever its phase.

    Same delta and same ``legal_builds`` filter as ``legal_orders_for_power``,
    so a power is listed here exactly when that function would hand it a
    non-empty menu (one owed builds with no site gets an empty one, not a lone
    ``WAIVE``; a retreat menu of nothing but disbands does not count).
    """
    if state.status is GameStatus.COMPLETED:
        return frozenset()  # nobody has anything left to order
    if state.phase_type is PhaseType.MOVEMENT:
        return frozenset(u.power for u in state.units)
    if state.phase_type is PhaseType.RETREAT:
        return frozenset(du.power for du in state.dislodged if du.retreats)

    powers = {u.power for u in state.units} | set(state.ownership.values())
    out: set[str] = set()
    for power in powers:
        delta = len(state.centers_of(power)) - len(state.units_of(power))
        if delta < 0 or (delta > 0 and legal_builds(power, state, map)):
            out.add(power)
    return frozenset(out)


def adjustments_owed(map: MapData, state: GameState, power: str) -> int:
    """How many build (or disband) orders ``power`` can usefully give this
    adjustment phase.

    A disband is owed per unit over the centre count. A build is owed per
    centre over the unit count *but only up to the number of distinct sites it
    can build on* (vacant, owned home centres): a power three centres up with
    one free home centre has one build to make, and the adjudicator waives the
    rest itself. Counting the raw delta asked for builds that cannot exist --
    the web and the bot offered three slots, and ``orders_status`` reported the
    power "incomplete" after it built on its only site, so W10's auto-process
    waited on it forever.
    """
    delta = len(state.centers_of(power)) - len(state.units_of(power))
    if delta <= 0:
        return -delta
    sites = {b.location.province for b in legal_builds(power, state, map)}
    return min(delta, len(sites))


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _loc_key(loc: Location) -> tuple[str, str]:
    return (loc.province, loc.coast or "")


def _unit_key(unit: Unit) -> tuple[str, str]:
    return _loc_key(unit.location)


def _unit_info(kind: UnitKind, location: Location) -> dict[str, Any]:
    return {
        "kind": kind.value,
        "location": str(location),
        "province": location.province,
        "coast": location.coast,
    }


def _can_reach(map: MapData, frm: Location, kind: UnitKind, dest_province: str) -> bool:
    """Whether a unit of ``kind`` at ``frm`` could reach (any coast of) ``dest_province``.

    Mirrors ``engine.orders.validation._can_reach_province`` (support range,
    which ignores the supported unit's specific coast). Duplicated locally
    rather than imported since it is a private helper of that module.
    """
    if kind is UnitKind.ARMY:
        return dest_province in map.army_moves(frm.province)
    return any(loc.province == dest_province for loc in map.fleet_moves(frm))


def _own_moves(map: MapData, unit: Unit) -> list[Location]:
    """Destinations ``unit`` could move to directly, coast-correct for fleets."""
    if unit.kind is UnitKind.ARMY:
        return sorted((Location(p) for p in map.army_moves(unit.province)), key=_loc_key)
    return sorted(map.fleet_moves(unit.location), key=_loc_key)


# -- MOVEMENT -----------------------------------------------------------------


def _convoy_shores(map: MapData, state: GameState) -> list[tuple[frozenset[str], frozenset[str]]]:
    """``(seas, shore)`` for each chain of fleet-held sea provinces: the connected
    seas, and every coastal province touching one of them. An army on a shore
    can be convoyed to any other province on the same shore -- the chain is
    only as long as the fleets actually on the board make it.
    """
    held = {
        u.province
        for u in state.units
        if u.kind is UnitKind.FLEET and map.province_type(u.province) is ProvinceType.WATER
    }
    chains: list[tuple[frozenset[str], frozenset[str]]] = []
    seen: set[str] = set()
    for start in sorted(held):
        if start in seen:
            continue
        seas: set[str] = set()
        frontier = [start]
        while frontier:
            sea = frontier.pop()
            if sea in seas:
                continue
            seas.add(sea)
            for loc in map.fleet_moves(Location(sea)):
                if loc.province in held and loc.province not in seas:
                    frontier.append(loc.province)
        seen |= seas
        shore = {
            loc.province
            for sea in seas
            for loc in map.fleet_moves(Location(sea))
            if map.province_type(loc.province) is ProvinceType.COAST
        }
        chains.append((frozenset(seas), frozenset(shore)))
    return chains


def _convoy_destinations(
    map: MapData,
    unit: Unit,
    chains: list[tuple[frozenset[str], frozenset[str]]],
    *,
    include_adjacent: bool = False,
) -> set[str]:
    """Provinces an army could be convoyed to: the other shores of every fleet
    chain it stands on. Its land neighbours are left out unless
    ``include_adjacent`` -- for a support those are plain moves already, but an
    army's own ``A X - Y VIA`` into a neighbour is the only way to ask for a
    (foreign) convoy there rather than walk (DATC 6.G.7)."""
    if unit.kind is not UnitKind.ARMY:
        return set()
    out: set[str] = set()
    for _seas, shore in chains:
        if unit.province in shore:
            out |= shore - {unit.province}
    if include_adjacent:
        return out
    return out - set(map.army_moves(unit.province))


def _movement_orders(
    map: MapData, state: GameState, power: str, units: list[Unit]
) -> tuple[dict[str, list[str]], list[str]]:
    orders_by_unit: dict[str, list[str]] = {}
    flat: list[str] = []
    all_units = sorted(state.units, key=_unit_key)
    chains = _convoy_shores(map, state)
    armies_by_province = {u.province: u for u in all_units if u.kind is UnitKind.ARMY}

    for u in units:
        key = f"{u.kind.value} {u.location}"
        own_kbp = {u.province: u.kind.value}
        bucket: list[str] = [format_order(Hold(power, unit=u.location), own_kbp)]

        for dest in _own_moves(map, u):
            bucket.append(format_order(Move(power, unit=u.location, dest=dest), own_kbp))

        for other in all_units:
            if other.province == u.province:
                continue
            support_kbp = {u.province: u.kind.value, other.province: other.kind.value}
            # A support-hold needs the supported unit in reach; a support-move
            # only its destination (``A BEL S A MUN - RUH`` is legal: BEL touches
            # RUH, not MUN). Skipping every unit out of reach hid those.
            if _can_reach(map, u.location, u.kind, other.province):
                bucket.append(
                    format_order(
                        SupportHold(power, unit=u.location, target=other.location), support_kbp
                    )
                )
            # Where ``other`` could go: by land/sea, and by convoy for an army on
            # a fleet chain's shore -- supporting a convoyed attack is ordinary play.
            by_convoy = [
                Location(p)
                for p in sorted(_convoy_destinations(map, other, chains))
                if p != u.province
                # A fleet cannot support a move only it could convoy: the
                # adjudicator voids that support (DATC 6.D.31).
                and (
                    u.kind is not UnitKind.FLEET
                    or convoy_route_possible(map, state, other.province, p, without=u.province)
                )
            ]
            # A support names the destination province, not a coast: a fleet
            # "may support an action anywhere in Spain ... without regard to the
            # separation of the coastline" (rulebook), and the bare form counts
            # whichever coast the mover takes, while a coasted support naming
            # the wrong coast is void (DATC 6.B.9). So ``F MAO - SPA/NC`` and
            # ``- SPA/SC`` give one ``S F MAO - SPA``.
            support_dests = dict.fromkeys(d.province for d in _own_moves(map, other) + by_convoy)
            for province in support_dests:
                dest = Location(province)
                if not _can_reach(map, u.location, u.kind, dest.province):
                    continue
                bucket.append(
                    format_order(
                        SupportMove(power, unit=u.location, origin=other.location, dest=dest),
                        support_kbp,
                    )
                )

        # Convoyed moves, and the convoys that carry them, along every chain of
        # fleet-held seas. Until this the menus (the web client's only way to
        # order, the bot's buttons) never offered an army a move by convoy at
        # all, and a fleet only a convoy between two provinces it touched itself,
        # so no convoy longer than one fleet could be ordered from either.
        for dest in sorted(_convoy_destinations(map, u, chains, include_adjacent=True)):
            bucket.append(
                format_order(
                    Move(power, unit=u.location, dest=Location(dest), via_convoy=True), own_kbp
                )
            )
        for seas, shore in chains:
            if u.kind is UnitKind.FLEET and u.province in seas:
                for origin in sorted(p for p in shore if p in armies_by_province):
                    for dest in sorted(shore - {origin}):
                        # A fleet is offered only where a simple route runs through it.
                        if not convoy_route_possible(map, state, origin, dest, through=u.province):
                            continue
                        bucket.append(
                            format_order(
                                Convoy(
                                    power,
                                    unit=u.location,
                                    origin=Location(origin),
                                    dest=Location(dest),
                                ),
                                {u.province: u.kind.value, origin: "A"},
                            )
                        )

        orders_by_unit[key] = bucket
        flat.extend(bucket)

    return orders_by_unit, flat


# -- RETREAT --------------------------------------------------------------


def _retreat_orders(power: str, dus: list[DislodgedUnit]) -> tuple[dict[str, list[str]], list[str]]:
    orders_by_unit: dict[str, list[str]] = {}
    flat: list[str] = []

    for du in dus:
        key = f"{du.kind.value} {du.location}"
        kbp = {du.province: du.kind.value}
        bucket: list[str] = []
        for dest in du.retreats:
            bucket.append(format_order(Retreat(power, unit=du.location, dest=dest), kbp))
        bucket.append(format_order(Disband(power, unit=du.location), kbp))
        orders_by_unit[key] = bucket
        flat.extend(bucket)

    return orders_by_unit, flat


# -- ADJUSTMENT -------------------------------------------------------------


def _adjustment_orders(
    map: MapData, state: GameState, power: str
) -> tuple[dict[str, list[str]], list[str], dict[str, Any]]:
    orders_by_unit: dict[str, list[str]] = {}
    flat: list[str] = []

    centers = len(state.centers_of(power))
    my_units = list(state.units_of(power))
    delta = centers - len(my_units)

    if delta > 0:
        builds = legal_builds(power, state, map)
        for b in builds:
            key = f"{b.kind.value} {b.location}"
            s = format_order(b, {b.location.province: b.kind.value})
            orders_by_unit.setdefault(key, []).append(s)
            flat.append(s)
        if builds:
            # With no free home centre the power has nothing to order: the
            # adjudicator waives its builds itself (``slots`` is 0), so the menu
            # offers no WAIVE either -- the clients say "nothing to order".
            flat.append("WAIVE")
        adjustment = {
            "delta": delta,
            "action": "build",
            "slots": adjustments_owed(map, state, power),
            "centers": centers,
            "units": len(my_units),
        }
    elif delta < 0:
        for u in sorted(my_units, key=_unit_key):
            key = f"{u.kind.value} {u.location}"
            s = format_order(Disband(power, unit=u.location), {u.province: u.kind.value})
            orders_by_unit[key] = [s]
            flat.append(s)
        adjustment = {
            "delta": delta,
            "action": "disband",
            "slots": -delta,
            "centers": centers,
            "units": len(my_units),
        }
    else:
        adjustment = {
            "delta": 0,
            "action": "none",
            "slots": 0,
            "centers": centers,
            "units": len(my_units),
        }

    return orders_by_unit, flat, adjustment
