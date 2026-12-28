"""One validation path for orders, shared by server, adjudicator precheck, everything.

``validate`` checks structural/topological legality of a single order against
a ``GameState`` and a ``MapData`` — it does not know about the other orders
submitted in the same phase (that's the adjudicator's job: cutting support,
resolving standoffs, matching convoy chains). It answers questions like "does
a unit belonging to this power actually stand here", "is the destination
reachable", "is the coast valid" — the kind of thing that is wrong no matter
what everyone else orders this phase.
"""

from __future__ import annotations

from dataclasses import dataclass

from engine.adjudicator.retreats import retreat_refusal, unreachable_reason
from engine.map_loader import MapData
from engine.types import (
    Build,
    Convoy,
    Disband,
    DislodgedUnit,
    GameState,
    Hold,
    Location,
    Move,
    Order,
    PhaseType,
    ProvinceType,
    Retreat,
    SupportHold,
    SupportMove,
    Unit,
    UnitKind,
    Waive,
)

__all__ = ["ValidationResult", "validate", "legal_builds"]


@dataclass(frozen=True)
class ValidationResult:
    """The outcome of validating one order: ``ok`` plus an optional reason."""

    ok: bool
    reason: str | None = None


def _find_unit(loc: Location, pool: frozenset[Unit]) -> Unit | None:
    for unit in pool:
        if unit.province == loc.province:
            return unit
    return None


def _can_reach_province(map: MapData, frm: Location, kind: UnitKind, dest_province: str) -> bool:
    """Whether a unit of ``kind`` at ``frm`` could move to (any coast of) ``dest_province``.

    Used for support range, which ignores the supported unit's specific coast.
    """
    if kind is UnitKind.ARMY:
        return dest_province in map.army_moves(frm.province)
    return any(loc.province == dest_province for loc in map.fleet_moves(frm))


# Which order shapes belong to which phase. Anything else is refused up front:
# the adjudicators ignore orders from the wrong phase, so accepting one at
# submit time would store it, show it as pending, and then drop it without a
# word -- a build typed during a movement phase, or a move typed during a
# retreat phase, would look accepted and do nothing.
_ORDERS_BY_PHASE: dict[PhaseType, tuple[type, ...]] = {
    PhaseType.MOVEMENT: (Hold, Move, SupportHold, SupportMove, Convoy),
    PhaseType.RETREAT: (Retreat, Disband),
    PhaseType.ADJUSTMENT: (Build, Disband, Waive),
}

_PHASE_LABEL: dict[PhaseType, str] = {
    PhaseType.MOVEMENT: "movement",
    PhaseType.RETREAT: "retreat",
    PhaseType.ADJUSTMENT: "adjustment",
}

_ORDER_LABEL: dict[type, str] = {
    Hold: "hold",
    Move: "move",
    SupportHold: "support",
    SupportMove: "support",
    Convoy: "convoy",
    Retreat: "retreat",
    Disband: "disband",
    Build: "build",
    Waive: "waive",
}

_ACCEPTED_LABEL: dict[PhaseType, str] = {
    PhaseType.MOVEMENT: "hold, move, support and convoy",
    PhaseType.RETREAT: "retreat and disband (for dislodged units)",
    PhaseType.ADJUSTMENT: "build, disband and waive",
}


def _has_nothing_to_order(power: str, state: GameState) -> bool:
    """A power with no dislodged unit in a retreat phase, or whose unit and centre
    counts match in an adjustment phase, has no order to give."""
    if state.phase_type is PhaseType.RETREAT:
        return not any(du.unit.power == power for du in state.dislodged)
    if state.phase_type is PhaseType.ADJUSTMENT:
        return len(state.centers_of(power)) == len(state.units_of(power))
    return False


def _check_phase(order: Order, state: GameState, map: MapData) -> ValidationResult | None:
    """Refuse an order whose kind does not belong to ``state.phase_type``."""
    if isinstance(order, _ORDERS_BY_PHASE[state.phase_type]):
        return None
    kind = _ORDER_LABEL[type(order)]
    phase = _PHASE_LABEL[state.phase_type]
    refusal = f"a {kind} order is not accepted during the {phase} phase ({state.phase_name})"
    if _has_nothing_to_order(order.power, state):
        # Say so plainly, rather than list the order kinds the phase accepts to a
        # power that owes none of them. The refusal's wording stays (DAIDE reads it).
        return ValidationResult(False, f"{order.power} has nothing to order this phase: {refusal}")
    # ``A BUR - RUH`` for a dislodged unit is a retreat written as a move:
    # show the retreat spelling rather than the list of accepted order kinds.
    if isinstance(order, Move) and state.phase_type is PhaseType.RETREAT:
        du = state.dislodged_at(order.unit.province)
        if du is not None and du.unit.power == order.power:
            kind_error = _check_ownership(order, du.unit)
            if kind_error is not None:
                return kind_error
            prefix = f"{du.unit.kind.value} {order.unit.province}"
            if any(legal.province == order.dest.province for legal in du.retreats):
                hint = f"to retreat, write {prefix} R {order.dest}"
            elif du.retreats:
                legal = sorted(du.retreats, key=str)
                why = retreat_refusal(
                    map,
                    du.unit,
                    order.dest,
                    du.attacker_origin,
                    {u.province for u in state.units},
                    state.contested,
                )
                reason = f"{order.dest} is not a legal retreat for {du.unit}"
                if why:
                    reason = f"{reason}: {why}"
                if len(legal) == 1:
                    hint = f"{reason}; to retreat, write {prefix} R {legal[0]}"
                else:
                    options = ", ".join(str(loc) for loc in legal)
                    hint = f"{reason}; to retreat, write {prefix} R <one of {options}>"
            else:
                hint = f"it has no legal retreat; write D {prefix} to disband"
            return ValidationResult(False, f"{refusal}; {hint}")
    return ValidationResult(
        False, f"{refusal}; only {_ACCEPTED_LABEL[state.phase_type]} orders are"
    )


def _check_adjustment_direction(order: Order, state: GameState) -> ValidationResult | None:
    """Refuse a build or waive from a power that has no build to make, and a
    disband from one that has no unit to remove (adjustment phase only; run
    after the order's own checks, whose reasons are more specific -- except
    when the power owes the other way, see ``_owes_the_other_way``).

    A power with more centres than units builds; one with fewer disbands; one
    with as many does neither. The adjudicator voids an order on the wrong
    side of that line, so accepting it at submit time only told the player
    ``success`` and then dropped it.
    """
    centers = len(state.centers_of(order.power))
    units = len(state.units_of(order.power))
    counts = f"{_plural(centers, 'supply centre')}, {_plural(units, 'unit')}"
    if isinstance(order, (Build, Waive)) and centers <= units:
        verb = "make" if isinstance(order, Build) else "waive"
        if centers == units:
            return ValidationResult(False, f"{order.power} has no build to {verb}: {counts}")
        return ValidationResult(
            False,
            f"{order.power} has no build to {verb} ({counts}); it must disband {_plural(units - centers, 'unit')}",
        )
    if isinstance(order, Disband) and centers >= units:
        if centers == units:
            return ValidationResult(False, f"{order.power} has no unit to disband: {counts}")
        return ValidationResult(
            False,
            f"{order.power} has no unit to disband ({counts}); it may build {_plural(centers - units, 'unit')}",
        )
    return None


def _owes_the_other_way(order: Order, state: GameState) -> ValidationResult | None:
    """The direction refusal, but only for a power that owes adjustments the
    other way: a build from a power owing disbands, a disband from one owing
    builds. A build from a power with nothing due comes first too ("no build to
    make", not "ROM is occupied"). That reason comes before the order's own checks -- ``BUILD A BER``
    from a power owing disbands said "BER is occupied", which is true (by the
    very units it must cut) and no help."""
    centers = len(state.centers_of(order.power))
    units = len(state.units_of(order.power))
    if centers == units and not isinstance(order, Build):
        return None
    return _check_adjustment_direction(order, state)


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def validate(order: Order, state: GameState, map: MapData) -> ValidationResult:
    """Validate ``order`` against the current ``state`` and ``map`` topology.

    The first check is the phase: an order whose kind has no meaning in
    ``state.phase_type`` is rejected before anything else is looked at, so a
    player is told *why* rather than having it silently ignored at
    adjudication (see ``_ORDERS_BY_PHASE``).
    """
    phase_error = _check_phase(order, state, map)
    if phase_error is not None:
        return phase_error

    if isinstance(order, Waive):
        return _check_adjustment_direction(order, state) or ValidationResult(True)

    if isinstance(order, Build):
        early = _owes_the_other_way(order, state)
        if early is not None:
            return early
        result = _validate_build(order, state, map)
        if not result.ok:
            return result
        return _check_adjustment_direction(order, state) or result

    if isinstance(order, Retreat):
        du = state.dislodged_at(order.unit.province)
        if du is None:
            return ValidationResult(False, f"no dislodged unit at {order.unit.province}")
        ownership_error = _check_ownership(order, du.unit)
        if ownership_error is not None:
            return ownership_error
        return _validate_retreat(order, du, state, map)

    if isinstance(order, Disband):
        if state.phase_type is PhaseType.ADJUSTMENT:
            early = _owes_the_other_way(order, state)
            if early is not None:
                return early
        if state.phase_type is PhaseType.RETREAT:
            du = state.dislodged_at(order.unit.province)
            unit = du.unit if du is not None else None
        else:
            unit = _find_unit(order.unit, state.units)
        if unit is None:
            return ValidationResult(False, f"no unit to disband at {order.unit.province}")
        ownership_error = _check_ownership(order, unit)
        if ownership_error is not None:
            return ownership_error
        if state.phase_type is PhaseType.ADJUSTMENT:
            return _check_adjustment_direction(order, state) or ValidationResult(True)
        return ValidationResult(True)

    # Hold / Move / SupportHold / SupportMove / Convoy: an on-board unit.
    unit = state.unit_at(order.unit.province)
    if unit is None:
        return ValidationResult(False, f"no unit at {order.unit.province}")
    ownership_error = _check_ownership(order, unit)
    if ownership_error is not None:
        return ownership_error
    if order.unit.coast is not None and unit.location.coast != order.unit.coast:
        return ValidationResult(
            False,
            f"unit at {order.unit.province} is on coast {unit.location.coast!r}, "
            f"not {order.unit.coast!r}",
        )

    if isinstance(order, Hold):
        return ValidationResult(True)
    if isinstance(order, Move):
        return _validate_move(order, unit, map)
    if isinstance(order, SupportHold):
        return _validate_support_hold(order, unit, map)
    if isinstance(order, SupportMove):
        return _validate_support_move(order, unit, map)
    if isinstance(order, Convoy):
        return _validate_convoy(order, unit, state, map)

    return ValidationResult(False, f"unsupported order type: {order.order_type}")


def _check_ownership(order: Order, unit: Unit) -> ValidationResult | None:
    if unit.power != order.power:
        return ValidationResult(
            False, f"unit at {unit.province} belongs to {unit.power}, not {order.power}"
        )
    written = getattr(order, "written_kind", None)
    if written is not None and written is not unit.kind:
        names = {UnitKind.ARMY: "an army", UnitKind.FLEET: "a fleet"}
        return ValidationResult(
            False, f"the unit in {unit.province} is {names[unit.kind]}, not {names[written]}"
        )
    return None


def _validate_move(order: Move, unit: Unit, map: MapData) -> ValidationResult:
    dest = order.dest
    kind = unit.kind
    if dest.province == unit.location.province:
        return ValidationResult(False, f"{unit.location} cannot move to its own province")

    # A non-adjacent army move between two coasts is a convoyed move whether or
    # not it says VIA (the rulebook writes ``A Lon-Bel``); the adjudicator
    # already treats it as one (``_uses_convoy``), so accept it as one here.
    convoyed = order.via_convoy or (
        kind is UnitKind.ARMY
        and not map.is_adjacent(unit.location, dest, kind)
        and map.province_type(unit.location.province) is ProvinceType.COAST
        and map.province_type(dest.province) is ProvinceType.COAST
    )
    if convoyed:
        if kind is not UnitKind.ARMY:
            return ValidationResult(False, "only an army may move via convoy")
        if map.province_type(unit.location.province) is not ProvinceType.COAST:
            return ValidationResult(
                False, f"{unit.location.province} is not coastal (required to embark a convoy)"
            )
        if map.province_type(dest.province) is not ProvinceType.COAST:
            return ValidationResult(
                False, f"{dest.province} is not coastal (required to disembark a convoy)"
            )
        return ValidationResult(True)

    if kind is UnitKind.FLEET and map.is_split_coast(dest.province) and dest.coast is None:
        # Infer the coast when only one is reachable (the adjudicator's
        # ``_move_dest_location`` does); demand one only when it is ambiguous.
        coasts = _reachable_coasts(map, unit.location, dest.province)
        if len(coasts) > 1:
            return ValidationResult(False, _must_name_coast("move", dest.province, coasts))
        if coasts:
            return ValidationResult(True)
    if not map.is_adjacent(unit.location, dest, kind):
        why = unreachable_reason(map, unit.location, kind, dest)
        if why is None:
            return ValidationResult(False, f"{dest} is not adjacent to {unit.location}")
        return ValidationResult(False, f"{unit} cannot reach {dest}: {why}")
    return ValidationResult(True)


def _validate_support_hold(order: SupportHold, unit: Unit, map: MapData) -> ValidationResult:
    if order.target.province == unit.location.province:
        return ValidationResult(False, "a unit cannot support itself")
    if not _can_reach_province(map, unit.location, unit.kind, order.target.province):
        return ValidationResult(
            False, f"{unit.location} cannot reach {order.target.province} to support"
        )
    return ValidationResult(True)


def _validate_support_move(order: SupportMove, unit: Unit, map: MapData) -> ValidationResult:
    if order.origin.province == unit.location.province:
        return ValidationResult(False, "a unit cannot support itself")
    if order.dest.province == unit.location.province:
        return ValidationResult(
            False, f"{unit.location} cannot support a move into its own province"
        )
    if order.origin.province == order.dest.province:
        return _no_move_to("support", order.origin)
    if not _can_reach_province(map, unit.location, unit.kind, order.dest.province):
        return ValidationResult(
            False, f"{unit.location} cannot reach {order.dest.province} to support a move"
        )
    return ValidationResult(True)


def _validate_convoy(order: Convoy, unit: Unit, state: GameState, map: MapData) -> ValidationResult:
    if unit.kind is not UnitKind.FLEET:
        return ValidationResult(False, "only a fleet may convoy")
    if map.province_type(unit.location.province) is not ProvinceType.WATER:
        return ValidationResult(False, "a convoying fleet must be in a sea space")
    if map.province_type(order.origin.province) is not ProvinceType.COAST:
        return ValidationResult(False, f"{order.origin.province} is not a coastal province")
    if map.province_type(order.dest.province) is not ProvinceType.COAST:
        return ValidationResult(False, f"{order.dest.province} is not a coastal province")
    if order.origin.province == order.dest.province:
        return _no_move_to("convoy", order.origin)
    # Only an army can be convoyed. The stored order is written with the unit
    # letters actually on the board, so a convoy of a fleet would be stored as
    # ``F ION C F ALB - APU`` -- a string the parser refuses.
    carried = state.unit_at(order.origin.province)
    if carried is None:
        return ValidationResult(False, f"no army at {order.origin.province} to convoy")
    if carried.kind is not UnitKind.ARMY:
        return ValidationResult(
            False, f"the unit at {order.origin.province} is a fleet; only an army can be convoyed"
        )
    return ValidationResult(True)


def _no_move_to(verb: str, origin: Location) -> ValidationResult:
    """Refuse a support or convoy of a "move" from a province into itself.

    No such move exists (``_validate_move`` refuses it, and the adjudicator
    voids it: ``_legal_move`` compares provinces, so ``SPA/NC - SPA/SC`` is
    one too), so the adjudicator always voids the support or convoy of it --
    accepting it told the player ``success`` and then dropped it.
    """
    return ValidationResult(
        False, f"{origin} cannot move to its own province, so there is no move to {verb}"
    )


def _reachable_coasts(map: MapData, frm: Location, province: str) -> list[str]:
    """The coasts of split-coast ``province`` a fleet at ``frm`` could move to."""
    return sorted(d.coast for d in map.fleet_moves(frm) if d.province == province and d.coast)


def _must_name_coast(verb: str, province: str, coasts: list[str]) -> str:
    named = " or ".join(f"{province}/{c}" for c in coasts)
    return f"fleet {verb} into split-coast {province} must name a coast ({named})"


def _validate_retreat(
    order: Retreat, du: DislodgedUnit, state: GameState, map: MapData
) -> ValidationResult:
    """Validate a retreat against the unit's precomputed legal destinations.

    ``du.retreats`` already encodes adjacency, post-resolution occupancy, the
    ``contested`` standoff set and the attacker-origin exclusion, so legality is
    exact membership -- except that a fleet naming no coast gets the sole legal
    coast when there is one (as a move does). A refusal says why, from
    ``retreat_refusal``: out of reach, the attacker's origin, occupied, or
    left empty by a standoff.
    """
    dest = order.dest
    unit = du.unit
    matches = [legal for legal in du.retreats if legal.province == dest.province]
    if any(legal.coast is None or legal.coast == dest.coast for legal in matches):
        return ValidationResult(True)
    if dest.coast is None and len(matches) == 1:
        return ValidationResult(True)
    if dest.coast is None and len(matches) > 1:
        coasts = sorted(legal.coast for legal in matches if legal.coast)
        return ValidationResult(False, _must_name_coast("retreat", dest.province, coasts))
    occupied = {u.province for u in state.units}
    why = retreat_refusal(map, unit, dest, du.attacker_origin, occupied, state.contested)
    reason = f"{dest} is not a legal retreat for {unit}"
    return ValidationResult(False, f"{reason}: {why}" if why else reason)


def legal_builds(power: str, state: GameState, map: MapData) -> list[Build]:
    """Candidate ``Build`` orders for ``power``, filtered by ``_validate_build``.

    Generates one candidate per home center per unit kind that could plausibly
    be built there (an army unless the center is water-only; a fleet for each
    coast of a split-coast center, else a single coastless fleet unless the
    center is landlocked) and keeps only the candidates ``_validate_build``
    accepts — home-centre / current-ownership / occupancy / land-vs-water /
    split-coast rules are not re-derived here, they live in one place.
    """
    candidates: list[Build] = []
    for province in sorted(map.home_centers.get(power, frozenset())):
        ptype = map.province_type(province)
        if ptype is not ProvinceType.WATER:
            candidates.append(Build(power, location=Location(province), kind=UnitKind.ARMY))
        if map.is_split_coast(province):
            for coast in map.coasts_of(province):
                candidates.append(
                    Build(power, location=Location(province, coast), kind=UnitKind.FLEET)
                )
        elif ptype is not ProvinceType.LAND:
            candidates.append(Build(power, location=Location(province), kind=UnitKind.FLEET))
    return [b for b in candidates if _validate_build(b, state, map).ok]


def _validate_build(order: Build, state: GameState, map: MapData) -> ValidationResult:
    loc = order.location
    province = loc.province

    if province not in map.home_centers.get(order.power, frozenset()):
        return ValidationResult(False, f"{province} is not a home supply center of {order.power}")
    if state.ownership.get(province) != order.power:
        return ValidationResult(False, f"{province} is not currently owned by {order.power}")
    if state.unit_at(province) is not None:
        return ValidationResult(False, f"{province} is occupied")

    ptype = map.province_type(province)
    if order.kind is UnitKind.FLEET:
        if ptype is ProvinceType.LAND:
            return ValidationResult(False, f"cannot build a fleet on landlocked {province}")
        if map.is_split_coast(province):
            if loc.coast is None or loc.coast not in map.coasts_of(province):
                return ValidationResult(
                    False, f"fleet build at split-coast {province} must name a valid coast"
                )
        elif loc.coast is not None:
            return ValidationResult(False, f"{province} has no coasts to choose from")
    else:
        if ptype is ProvinceType.WATER:
            return ValidationResult(False, f"cannot build an army at sea: {province}")
        if loc.coast is not None:
            return ValidationResult(False, "an army build may not specify a coast")

    return ValidationResult(True)
