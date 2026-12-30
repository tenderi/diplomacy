"""New-engine game service: the server's single entry point to the rules core.

Wraps the pure engine (``game.Game`` + ``serialization`` + ``orders.parser``
+ ``orders.validation``) over ``GameRepo`` persistence. Routes, the CLI ``Server``
and DAIDE all go through this — none of them touch engine internals.

State lives as a serialized ``GameState`` in ``games.state_json``; submitted orders
accumulate in ``games.pending_orders`` until ``process_turn`` adjudicates them and
advances the phase (the phase machine inserts retreat/adjustment phases as needed).
"""

from __future__ import annotations

import random
import re
from collections import Counter
from dataclasses import replace
from datetime import datetime
from typing import Any, Iterable, Optional, Sequence

from persistence.game_repo import PhaseInputsChangedError, StaleGameError
from engine.adjudicator.movement import convoy_route_possible
from engine.adjudicator.retreats import compute_retreat_options
from engine.map_loader import MapData, load_standard_map
from engine.game import Game, powers_on_board
from engine.orders.parser import OrderParseError, format_order, parse_order
from engine.orders.validation import legal_builds, validate
from engine.simple_ai import generate_orders
from engine.serialization import (
    location_from_str,
    order_from_dict,
    resolution_to_dict,
    state_from_dict,
    state_to_dict,
    unit_to_dict,
)
from engine.types import (
    Build,
    Disband,
    GameState,
    GameStatus,
    Location,
    Move,
    Order,
    PhaseType,
    ProvinceType,
    Season,
    SupportHold,
    SupportMove,
    Unit,
    UnitKind,
    VICTORY_CENTERS,
    Waive,
)
from server.legal_orders import adjustments_owed, powers_with_orders_to_give
from server.order_notes import order_notes, own_unit_support_note

__all__ = [
    "DEMO_MAP_NAME",
    "GameService",
    "GameOverError",
    "OrderError",
    "StaleGameError",
    "board_view",
    "kind_by_province_of",
]

# The bot's demo game (``/start`` → "Try a demo game") is a standard board whose
# ``map_name`` marks it: there, and only there, the civil-disorder dummies play
# ``engine.simple_ai`` moves instead of standing still, so a solo player sees a
# board that reacts.
DEMO_MAP_NAME = "demo"

# How many times ``process_turn`` re-adjudicates when an order or concession
# lands between its read and its write (``PhaseInputsChangedError``).
_ADJUDICATION_ATTEMPTS = 5

# The reply to a WAIVE from a power owed builds that has nowhere to build.
_NO_SITE_WAIVE_NOTE = (
    "nothing to waive: you have no free home centre of your own to build on, "
    "so your builds are waived anyway"
)


class OrderError(ValueError):
    """A submitted order was ill-formed or illegal for the current state."""


class GameOverError(ValueError):
    """A write was attempted against a game that has already ended.

    Deliberately *not* an ``OrderError`` subclass: routes map ``OrderError`` to
    404 ("game not found"), and a finished game is very much found. Callers map
    this to 409 -- the request conflicts with the game's state.
    """


class PowerEliminatedError(GameOverError):
    """A write for a power that is out of the game (conceded, or no units and
    no centres left) while the game goes on: it may not concede again or vote on
    a draw. A ``GameOverError`` -- the game is over *for that power* -- so every
    route that maps ``GameOverError`` to 409 maps this too."""


class PowerNotVotingError(PowerEliminatedError):
    """A draw vote from a power the quorum does not count: it is still in the game
    but has no unit on the board (a power waiting to build in Winter), or it is a
    civil-disorder dummy. Counting it would announce a vote that changes nothing,
    so it is refused with the same 409 as an eliminated power."""


def _order_str(result: dict[str, Any]) -> str:
    """A stored result's order as text: the ``order_str`` ``process_turn`` saved, or
    (for a result stored before it did) one formatted from the order."""
    return str(result.get("order_str") or format_order(order_from_dict(result["order"])))




class GameService:
    def __init__(self, repo: Any, map: Optional[MapData] = None) -> None:
        self._repo = repo
        self._map = map or load_standard_map()

    @property
    def map(self) -> MapData:
        return self._map

    # -- lifecycle --------------------------------------------------------

    def create_game(
        self,
        game_id: Optional[str] = None,
        map_name: str = "standard",
        phase_length_seconds: Optional[int] = None,
        created_by_user_id: Optional[int] = None,
        dummy_powers: Optional[list[str]] = None,
        auto_process: bool = False,
        join_password_hash: Optional[str] = None,
        deadline_schedule: Optional[dict[str, Any]] = None,
        anonymous: bool = False,
        random_powers: bool = False,
        daide: bool = False,
    ) -> str:
        """Create a fresh standard game at its opening movement phase.

        ``phase_length_seconds`` is stored for later use by
        ``POST /games/{id}/deadline`` (a caller may arm a deadline from it
        explicitly); it does not itself set a deadline, and nothing re-arms one
        automatically after a turn is processed.

        ``deadline_schedule`` (``server.deadline_schedule`` stored form) is the
        game's weekly schedule; it arms the first deadline once the game fills.

        ``anonymous`` hides who plays which power for the game's whole life
        (announcements name the power alone); it cannot be changed later.

        ``random_powers``: players do not choose a power -- each join is seated
        in a random open one. Also fixed for the game's life.

        ``daide``: the DAIDE listener's game. Its seats are live DAIDE
        connections, not seat rows, so it is exempt from the full-table rule
        (``api.shared.unseated_powers``).

        The opening board is recorded as the game's turn-0 snapshot.

        Returns the game's id (the integer PK as a string when not supplied).
        """
        opening = self.opening_snapshot()
        return self._repo.create(
            map_name=map_name,
            state_json=opening["state"],
            phase_code=opening["phase_code"],
            game_id=game_id,
            phase_length_seconds=phase_length_seconds,
            created_by_user_id=created_by_user_id,
            dummy_powers=_check_dummy_set(dummy_powers or [], self._map),
            auto_process=auto_process,
            join_password_hash=join_password_hash,
            deadline_schedule=deadline_schedule,
            anonymous=anonymous,
            random_powers=random_powers,
            daide=daide,
            opening_board={"units": opening["units"], "supply_centers": opening["supply_centers"]},
        )

    def load(self, game_id: str) -> Optional[Game]:
        sj = self._repo.get_state_json(game_id)
        if sj is None:
            return None
        return Game(map=self._map, state=state_from_dict(sj))

    def exists(self, game_id: str) -> bool:
        return self._repo.exists(game_id)

    # -- orders -----------------------------------------------------------

    def submit_orders(
        self,
        game_id: str,
        power: str,
        order_strings: list[str],
        *,
        merge: bool = False,
        keep_stored: bool = False,
        expected_phase_code: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Validate and store ``power``'s orders for the current phase.

        ``expected_phase_code`` is the phase the caller composed these orders
        for (EF1). If the game is in another phase, or moves on before the
        orders are written, ``StaleGameError`` is raised and nothing is stored:
        the write is pinned on the locked row, not on this load. Without it the
        orders are for whatever phase is current.

        ``merge=False`` (the web client, which always sends the full set)
        replaces the power's orders. ``merge=True`` (every bot path) adds these
        to what is already there, a new order for a unit replacing that unit's
        old one: the bot sends orders one at a time (``/selectunit``, or
        several ``/order`` messages), and until this each one silently wiped
        the ones before it -- a player ordered three units and only the last
        moved. An order that fails validation never displaces a good one.

        In an adjustment phase a merged build or disband past the power's count
        displaces its oldest stored one (``_make_room``), unless ``keep_stored``
        (DAIDE, whose rules answer the surplus order ``NMB``/``NMR``): then the
        stored orders stay and the new ones that do not fit are refused.

        Returns one result dict per order (``{order, ok, reason}``). Raises
        ``OrderError`` if the game does not exist and ``GameOverError`` if it
        has ended. Individual illegal orders are reported (``ok=False``) but do
        not abort the batch.
        """
        game = self.load(game_id)
        if game is None:
            raise OrderError(f"game {game_id} not found")
        _require_active(game, game_id, "no further orders are accepted")
        power = power.upper()
        state = game.state
        if expected_phase_code is not None and state.phase_name != expected_phase_code:
            raise StaleGameError(
                f"game {game_id}: expected phase {expected_phase_code!r}, the game is in {state.phase_name!r}"
            )
        results, accepted, accepted_keys = self._check_orders(state, power, order_strings)
        adjusting = state.phase_type is PhaseType.ADJUSTMENT
        slots = adjustments_owed(self._map, state, power) if adjusting else 0

        # The stored orders ``_make_room`` pushed out, filled in by ``store``.
        dropped: list[str] = []
        # The stored adjustment orders a new one for the same site or unit replaced.
        swapped: list[tuple[str, str]] = []  # (new order, old order)
        # The stored orders a fully refused replacement left in place.
        kept_orders: list[str] = []
        # With ``keep_stored``: how many of ``accepted`` fit beside the stored
        # orders (the rest are refused), and how many stored orders stay.
        fit: list[int] = []

        def store(pending: dict[str, list[str]]) -> dict[str, list[str]]:
            dropped.clear()
            swapped.clear()
            kept_orders.clear()
            fit.clear()
            new_orders = accepted
            if merge:
                kept = []
                for existing in pending.get(power, []):
                    parsed = self._parse_stored(existing, power)
                    if parsed is None:
                        # Unreadable (stored under older rules): adjudication
                        # skips it anyway; keep it rather than 500 the merge.
                        kept.append(existing)
                        continue
                    key = _order_key(parsed)
                    if key is None or key not in accepted_keys:
                        kept.append(existing)
                    elif adjusting and existing not in accepted:
                        new = next(
                            (a for a in accepted if (p := self._parse_stored(a, power)) is not None and _order_key(p) == key),
                            None,
                        )
                        if new is not None:
                            swapped.append((new, existing))
                if adjusting and keep_stored:
                    room = max(slots - len(kept), 0)
                    fit.extend((room, len(kept)))
                    return {**pending, power: kept + accepted[:room]}
                if adjusting:
                    kept, pushed_out = self._make_room(kept, len(accepted), slots, power)
                    dropped.extend(pushed_out)
                new_orders = kept + accepted
            elif not accepted and results and pending.get(power):
                # A request refused in full changes nothing: the power keeps
                # the plan it already had.
                kept_orders.extend(pending.get(power, []))
                return pending
            else:
                dropped.extend(o for o in pending.get(power, []) if o not in accepted)
            return {**pending, power: new_orders}

        # One locked read-modify-write, and only if the phase these orders were
        # validated against is still the live one (StaleGameError otherwise).
        stored = self._repo.modify_pending_orders(game_id, store, expected_phase_code=state.phase_name)
        self._attach_notes(
            state, power, results, stored.get(power, []), self._waits_for_every_unit(game_id)
        )
        if not merge and not accepted and kept_orders:
            # Nothing in the replacement was accepted, so the stored orders were
            # left alone; no accepted result exists to carry the news, so the
            # first (refused) result does.
            results[0]["note"] = (
                "none of these orders was accepted, so nothing was changed. "
                f"Your earlier orders stand: {', '.join(kept_orders)}"
            )
        elif merge and fit:
            _refuse_surplus(results, len(accepted), fit[0], fit[1], state, power, slots)
            _report_replaced(results, [], state, power, slots, swapped)
        elif merge:
            _report_replaced(results, dropped, state, power, slots, swapped)
        return results

    def _check_orders(
        self, state: GameState, power: str, order_strings: list[str]
    ) -> tuple[list[dict[str, Any]], list[str], set[str]]:
        """Parse and validate one power's orders against ``state``.

        Returns ``(results, accepted, accepted_keys)``: one ``{order, ok, reason}``
        per non-blank input, the accepted orders as storable strings, and the
        provinces (``_order_key``) those orders are for.
        """
        # Stored strings are re-parsed at adjudication, where the A/F letter
        # decides whether a destination coast survives (an army's is dropped).
        # Without the board's real kinds, ``F MAO - SPA/NC`` was stored as
        # ``A MAO - SPA/NC``, came back as a coastless move and was VOID.
        kinds = kind_by_province_of(state)
        results: list[dict[str, Any]] = []
        accepted: list[str] = []
        accepted_keys: set[str] = set()
        # Parallel to ``accepted``: each accepted order parsed, and its results index.
        accepted_orders: list[Order] = []
        accepted_at: list[int] = []
        # One order per line or per ``;``: a client may paste several in one string.
        for raw in (part.strip() for chunk in order_strings for part in re.split(r"[;\n]", chunk)):
            if not raw:
                continue
            try:
                order = parse_order(raw, power=power, map=self._map)
            except OrderParseError as exc:
                results.append({"order": raw, "ok": False, "reason": f"parse error: {exc}"})
                continue
            vr = validate(order, state, self._map)
            if vr.ok and isinstance(order, Waive) and self._owed_builds_without_a_site(state, power):
                # Owed builds but no free home centre: the adjudicator waives
                # them itself and the power is not waited on. A typed WAIVE
                # says just that, so accept it as the no-op it is instead of
                # refusing it as "0 builds; 1 build/waive submitted".
                results.append({"order": raw, "ok": True, "reason": None, "stored": None, "note": _NO_SITE_WAIVE_NOTE})
                continue
            if vr.ok:
                needs_convoy = (
                    isinstance(order, Move)
                    and kinds.get(order.unit.province) == "A"
                    and not self._map.is_adjacent(order.unit, order.dest, UnitKind.ARMY)
                )
                if needs_convoy and not order.via_convoy:  # type: ignore[union-attr]
                    # A valid non-adjacent army move is a convoyed one (``A NWY - YOR``).
                    # Store it as ``... VIA`` so the map overlay and DAIDE (which read
                    # ``via_convoy``) show it as the convoy the adjudicator resolves.
                    order = replace(order, via_convoy=True)
                order = _with_board_coasts(order, state)
                stored = format_order(order, _with_typed_kind(order, raw, kinds))
                # The stored string is what adjudication (and the merge in
                # ``submit_orders``) parses back. An order that validates but
                # whose stored form does not parse would 500 the whole batch
                # there; refuse it here, as one rejected order, instead.
                try:
                    parse_order(stored, power=power, map=self._map)
                except OrderParseError as exc:
                    results.append({"order": raw, "ok": False, "reason": f"parse error: {exc}"})
                    continue
                key = _order_key(order)
                if key is not None and key in accepted_keys:
                    # Two orders for one unit (or build site) in one submission:
                    # the later one stands, as it would across two submissions.
                    # Both used to be stored and the adjudicator kept one --
                    # the last move but the *first* build -- without a word.
                    i = next(i for i, o in enumerate(accepted_orders) if _order_key(o) == key)
                    # The same order twice is not a replacement: say so plainly.
                    note = (
                        "listed twice in this submission; counted once"
                        if accepted[i] == stored
                        else f"replaced by a later order in this submission: {raw}"
                    )
                    results[accepted_at[i]] = {
                        "order": results[accepted_at[i]]["order"],
                        "ok": True,
                        "reason": None,
                        "superseded_by": raw,
                        "note": note,
                    }
                    del accepted[i], accepted_orders[i], accepted_at[i]
                accepted.append(stored)
                accepted_orders.append(order)
                accepted_at.append(len(results))
                if key is not None:
                    accepted_keys.add(key)
                result: dict[str, Any] = {"order": raw, "ok": True, "reason": None, "stored": stored}
                if needs_convoy:
                    # Accepted, but it can only succeed if fleets convoy it:
                    # ``_attach_notes`` names the fleets (or says none can).
                    result["needs_convoy"] = True
                own = state.unit_at(order.dest.province) if isinstance(order, SupportMove) else None
                if own is not None and own.power == power:
                    # Legal, but void unless that unit moves away (DATC 6.D.10).
                    result["note"] = own_unit_support_note(own.kind.value, own.location)
                results.append(result)
            else:
                results.append({"order": raw, "ok": False, "reason": vr.reason})

        slots = adjustments_owed(self._map, state, power) if state.phase_type is PhaseType.ADJUSTMENT else None
        if slots is not None and len(accepted_orders) > slots:
            # Each order passed on its own, and validation already refused one on
            # the wrong side (a build when disbands are owed): every accepted
            # order here is a build/waive, or every one a disband. Together they
            # may still ask for more than the power has -- two builds for one
            # slot, two waives. The adjudicator honours them in order and voids
            # the rest, so refuse the excess (the later ones), naming the count.
            n = len(accepted_orders)
            if isinstance(accepted_orders[0], Disband):
                reason = f"{power} has {_plural(slots, 'disband')}; {_plural(n, 'disband')} submitted"
            else:
                reason = (
                    f"{power} has {_plural(slots, 'build')}; "
                    f"{_plural(n, 'build/waive', 'builds/waives')} submitted"
                )
            for i in range(slots, n):
                results[accepted_at[i]] = {"order": results[accepted_at[i]]["order"], "ok": False, "reason": reason}
                key = _order_key(accepted_orders[i])
                if key is not None:
                    accepted_keys.discard(key)
            del accepted[slots:]
        return results, accepted, accepted_keys

    def _attach_notes(
        self,
        state: GameState,
        power: str,
        results: list[dict[str, Any]],
        own: list[str],
        waits_for_units: bool = False,
    ) -> None:
        """Give each result its helper ``notes`` (``server.order_notes``), computed
        against ``own`` -- the power's whole stored order set after this write --
        and nothing else: no other power's pending orders. A refused order is
        explained in the context of that set. An accepted move that needs a
        convoy takes the helper's convoy note as its ``note`` (it names the fleets
        that could carry it, or says none can); one the player's own convoy
        orders already carry has none."""
        refused = [r["order"] for r in results if not r["ok"]]
        helper = order_notes(self._map, state, power, [*own, *refused], waits_for_units=waits_for_units)
        by_order: dict[str, list[dict[str, str]]] = {}
        for entry in helper["orders"]:
            by_order.setdefault(entry["order"], entry["notes"])
        for r in results:
            if r.get("superseded_by"):
                r["notes"] = []
                continue
            notes = by_order.get(r["stored"] if r["ok"] else r["order"], [])
            r["notes"] = notes
            if r.pop("needs_convoy", False) and "note" not in r:
                convoy = [n for n in notes if n["code"] in ("needs_convoy", "no_convoy_route")]
                if convoy:
                    r["note"] = convoy[0]["text"]

    def order_notes(
        self, game_id: str, power: str, orders: Optional[list[str]] = None, *, merge: bool = False
    ) -> dict[str, Any]:
        """Helper notes (``server.order_notes``) for ``power``'s own orders.

        ``orders=None`` explains the power's stored orders; otherwise ``orders``
        is a draft: the whole set (``merge=False``, the web form) or orders to
        lay over the stored ones as a merged submission would (``merge=True``,
        the bot's one-at-a-time picks). Only this power's stored orders are
        read. Raises ``OrderError`` for an unknown game.
        """
        game = self.load(game_id)
        if game is None:
            raise OrderError(f"game {game_id} not found")
        power = power.upper()
        stored = list(self._repo.get_pending_orders(game_id).get(power, []))
        if orders is None:
            own = stored
        elif merge:
            keys = set()
            for raw in orders:
                parsed = self._parse_stored(raw, power) if raw.strip() else None
                key = _order_key(parsed) if parsed is not None else None
                if key is not None:
                    keys.add(key)
            kept = []
            for existing in stored:
                parsed = self._parse_stored(existing, power)
                if parsed is None or _order_key(parsed) not in keys:
                    kept.append(existing)
            own = kept + list(orders)
        else:
            own = list(orders)
        return order_notes(self._map, game.state, power, own, waits_for_units=self._waits_for_every_unit(game_id))

    def _waits_for_every_unit(self, game_id: str) -> bool:
        """Auto-process is on and no deadline would process the turn anyway, so
        it waits for an explicit order for every unit (``_orders_complete``)."""
        meta = self._repo.get_meta(game_id) or {}
        return bool(meta.get("auto_process")) and meta.get("deadline") is None

    def _make_room(self, kept: list[str], n_new: int, slots: int, power: str) -> tuple[list[str], list[str]]:
        """Trim a power's stored adjustment orders so that, with ``n_new`` new
        ones added, they do not exceed its ``slots``. Returns ``(kept,
        dropped)``: the stored orders that stay, and those pushed out, both in
        stored order (``submit_orders`` tells the player about the latter).

        The bot sends adjustment orders one at a time, each adding to the
        last, and the adjudicator honours them in order up to the count: a
        stored ``BUILD F KIE`` followed by a new ``WAIVE`` built in Kiel and
        voided the waive. The newest orders win -- stored waives go first (a
        build sent after a waive replaces it), then the oldest stored orders.
        The new orders were already held to ``slots`` by ``_check_orders``.
        """
        excess = len(kept) + n_new - slots
        if excess <= 0:
            return kept, []
        waives = [i for i, s in enumerate(kept) if isinstance(self._parse_stored(s, power), Waive)]
        others = [i for i in range(len(kept)) if i not in waives]
        drop = set((waives + others)[:excess])
        return (
            [s for i, s in enumerate(kept) if i not in drop],
            [s for i, s in enumerate(kept) if i in drop],
        )

    def _owed_builds_without_a_site(self, state: GameState, power: str) -> bool:
        """An adjustment phase in which ``power`` has more centres than units
        but no vacant, owned home centre to build on: it can only waive, and the
        adjudicator does that for it (``powers_with_orders_to_give`` leaves it out)."""
        return (
            state.phase_type is PhaseType.ADJUSTMENT
            and len(state.centers_of(power)) > len(state.units_of(power))
            and adjustments_owed(self._map, state, power) == 0
        )

    def _parse_stored(self, stored: str, power: str) -> Optional[Order]:
        """A stored pending-order string parsed, or ``None`` if it no longer parses.

        Stored strings were valid when submitted, but one written under older
        grammar rules can fail now; adjudication skips such a string, and every
        other reader must too rather than raise out of a player's request.
        """
        try:
            return parse_order(stored, power=power.upper(), map=self._map)
        except OrderParseError:
            return None

    def _orders_complete(self, power: str, state: GameState, orders: list[str]) -> bool:
        """Has ``power`` given an order to everything that must act this phase?

        Movement: every unit. Retreat: every dislodged unit with somewhere to
        go (a unit with no retreat is disbanded whatever it is told). Adjustment: as
        many builds/waives, or disbands, as it is owed (``adjustments_owed``:
        builds capped at the sites it can actually build on). W10's auto-processing
        waits for this, not merely for *an* order: bot players send orders one
        at a time, and the turn must not run after the first. (A unit meant to
        stand still needs an explicit hold.)
        """
        # An unreadable stored order is skipped at adjudication, so it orders nothing.
        parsed = [o for o in (self._parse_stored(s, power) for s in orders) if o is not None]
        ordered = {_order_key(o) for o in parsed} - {None}
        if state.phase_type == PhaseType.MOVEMENT:
            return {u.location.province for u in state.units_of(power)} <= ordered
        if state.phase_type == PhaseType.RETREAT:
            must_act = {du.unit.location.province for du in state.dislodged if du.unit.power == power and du.retreats}
            return must_act <= ordered
        return len(parsed) >= adjustments_owed(self._map, state, power)

    def require_active(self, game_id: str, action: str) -> None:
        """Raise ``GameOverError`` if the game has ended (a missing game passes:
        the caller's own lookup answers that)."""
        game = self.load(game_id)
        if game is not None:
            _require_active(game, game_id, action)

    def clear_orders(self, game_id: str, power: str, expected_phase_code: Optional[str] = None) -> None:
        """Drop ``power``'s pending orders. Given ``expected_phase_code``, raises
        ``StaleGameError`` (nothing cleared) if the game has since moved to
        another phase, so a clear cannot wipe the new phase's orders."""
        power = power.upper()
        self._repo.modify_pending_orders(
            game_id,
            lambda pending: {p: o for p, o in pending.items() if p != power},
            expected_phase_code=expected_phase_code,
        )

    def cancel_order(
        self, game_id: str, power: str, order: Order, expected_phase_code: Optional[str] = None
    ) -> bool:
        """Drop ``power``'s one pending order for the unit (or build site) that
        ``order`` is for; a ``WAIVE`` drops one stored waive. Returns whether
        an order was removed. One locked read-modify-write, like ``clear_orders``,
        and ``expected_phase_code`` refuses (``StaleGameError``) a game that has
        since moved on."""
        power = power.upper()
        key = _order_key(order)
        removed = False

        def change(pending: dict[str, list[str]]) -> dict[str, list[str]]:
            nonlocal removed
            removed = False
            kept: list[str] = []
            for stored in pending.get(power, []):
                parsed = self._parse_stored(stored, power)
                matches = parsed is not None and (
                    isinstance(parsed, Waive) if isinstance(order, Waive) else _order_key(parsed) == key
                )
                if matches and not removed:
                    removed = True
                    continue
                kept.append(stored)
            if not removed:
                return pending
            updated = {p: o for p, o in pending.items() if p != power}
            if kept:
                updated[power] = kept
            return updated

        self._repo.modify_pending_orders(game_id, change, expected_phase_code=expected_phase_code)
        return removed

    # -- turn processing --------------------------------------------------

    def process_turn(
        self,
        game_id: str,
        expected_phase_code: Optional[str] = None,
        *,
        honour_wait_flags: bool = False,
        expected_deadline: Optional[datetime] = None,
        absent: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """Adjudicate all pending orders, advance the phase, persist, clear orders.

        Raises ``StaleGameError`` if another process already advanced this game's
        phase between the ``load`` above and the write below (the phase this call
        loaded no longer matches what's persisted) -- the caller (an HTTP route)
        should surface that as 409 rather than silently re-adjudicating or
        clobbering the concurrent result.

        ``expected_phase_code`` is the phase the caller decided to process (the
        deadline scheduler passes the phase of the row whose deadline fell due).
        If the stored phase is already another one, the game moved on after the
        caller looked, and this raises ``StaleGameError`` instead of
        adjudicating a phase nobody has had a chance to order for.

        ``honour_wait_flags`` (auto-processing only) refuses the write with
        ``WaitFlagRaisedError``, a ``StaleGameError``, if a wait flag is up on
        the locked row: one raised after the caller's readiness check (DH4).
        Nothing is written. A deadline and the manual process ignore flags.
        A flag held by one of the ``absent`` powers is ignored there, as
        ``ready_to_auto_process`` ignores it: the caller passes both the same set.

        ``expected_deadline`` (the deadline scheduler only) is the deadline the
        caller saw fall due; if the locked row holds another one, someone moved
        or cleared it meanwhile and the write is refused with
        ``DeadlineChangedError``, a ``StaleGameError`` (EF3). Nothing is written.
        """
        for attempt in range(_ADJUDICATION_ATTEMPTS):
            try:
                return self._process_turn_once(
                    game_id, expected_phase_code, honour_wait_flags, expected_deadline, absent
                )
            except PhaseInputsChangedError:
                # An order or a concession landed mid-adjudication; the phase is
                # still ours to process, so adjudicate it again with them.
                if attempt == _ADJUDICATION_ATTEMPTS - 1:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def _process_turn_once(
        self,
        game_id: str,
        expected_phase_code: Optional[str] = None,
        honour_wait_flags: bool = False,
        expected_deadline: Optional[datetime] = None,
        absent: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        sj = self._repo.get_state_json(game_id)
        if sj is None:
            raise OrderError(f"game {game_id} not found")
        game = Game(map=self._map, state=state_from_dict(sj))
        if expected_phase_code is not None and game.state.phase_name != expected_phase_code:
            # The save below checks the phase *this call* loaded; this checks the
            # one the caller meant. (BN6)
            raise StaleGameError(
                f"game {game_id}: expected phase {expected_phase_code!r}, "
                f"found {game.state.phase_name!r}; already processed concurrently"
            )
        _require_active(game, game_id, "the turn cannot be processed")

        submitted = self._repo.get_pending_orders(game_id)
        # Read once: the turn's demo moves and its BZ4 ending are decided on
        # these, and the save is guarded by them (CB1).
        dummies = self.dummy_powers(game_id)
        pending = {**submitted, **self._demo_ai_orders(game_id, game, submitted, dummies)}
        orders = []
        for power, strings in pending.items():
            for s in strings:
                try:
                    orders.append(parse_order(s, power=power.upper(), map=self._map))
                except OrderParseError:
                    continue

        resolution, next_game = game.adjudicate(orders)
        # BL6: a turn that leaves one power standing (or none) ends the game, in
        # the same write as the turn itself, so the turn result and the end are
        # one event and announced once (``notify_turn_processed``).
        next_game = self._last_standing_end(next_game, dummies) or next_game

        # Record the orders players actually submitted (with truthful A/F letters
        # against the pre-adjudication board) before pending is cleared.
        history_entry = {
            power: strings for power, strings in
            self._humanize_orders(pending, game.state).items() if strings
        }

        # Decorate each result with a truthful order_str, computed against the
        # *pre-adjudication* board (game.state) -- the only place a fleet at a
        # non-split-coast province can still be told apart from an army, since
        # a successful move relocates the unit and a resolution fetched after a
        # reload has no other way to recover which kind made the order (see
        # last_resolution_view's docstring / kind_by_province_of).
        resolution_dict = _resolution_dict(resolution, game.state)
        # Powers this turn put out (BS2): kept with the turn so its notification
        # tells the table once, and never mistakes an earlier concession for it.
        resolution_dict["eliminated"] = sorted(next_game.eliminated_powers() - game.eliminated_powers())
        # BW1: what the turn DM tells each power about its own units -- which held
        # for want of an order (the engine made up their order), and which centres
        # changed hands (only a Fall turn changes ownership).
        ordered = {(o.power, o.unit.province) for o in orders if isinstance(getattr(o, "unit", None), Location)}
        for r in resolution_dict["results"]:
            unit = r["order"].get("unit")
            if unit is not None and (r["order"]["power"], unit.split("/")[0]) not in ordered:
                r["unordered"] = True
        # DP3: a waive has no unit. The engine puts a power's own WAIVE orders first and
        # the builds it left unused after them, so those beyond its own count are unordered.
        own_waives = Counter(o.power for o in orders if isinstance(o, Waive))
        for r in resolution_dict["results"]:
            if r["order"]["type"] == "WAIVE" and r["result"] == "WAIVE":
                if own_waives[r["order"]["power"]] > 0:
                    own_waives[r["order"]["power"]] -= 1
                else:
                    r["unordered"] = True
        resolution_dict["centres"] = _centre_changes(game.state.ownership, next_game.state.ownership)
        deadline_spent = self._repo.save_state(
            game_id,
            state_to_dict(next_game.state),
            phase_code=next_game.state.phase_name,
            status=next_game.state.status.value.lower(),
            expected_phase_code=game.state.phase_name,
            # What was adjudicated must still be what is stored, or an order /
            # concession that arrived meanwhile would vanish (retried above).
            expected_pending_orders=submitted,
            expected_state_json=sj,
            # A seat made a dummy meanwhile may leave only dummies after this
            # turn; its own end check ran on the board before it (CB1).
            expected_dummy_powers=dummies,
            refuse_if_waiting=honour_wait_flags,
            expected_deadline=expected_deadline,
            # A power out of the game cannot hold the table up (DO1); the board
            # it is out on is the one ``expected_state_json`` pins. Nor can a
            # dummy (``expected_dummy_powers`` pins the set): nobody can lower it.
            # Nor can a power ``absent`` from a DAIDE game (EK2).
            wait_flags_ignored=game.eliminated_powers() | dummies | absent,
            last_resolution=resolution_dict,
            order_history_entry=history_entry,
            # Same dict as ``last_resolution``, but kept per turn so it survives
            # the next ``process_turn``.
            resolution_history_entry=resolution_dict,
            # The new board's map_snapshots row, for /history/{turn} and /replay.
            board=_snapshot_board(next_game.state),
        )
        # save_state cleared pending orders and draw votes in the same
        # transaction: both are scoped to the phase just processed.
        return {
            "phase": next_game.state.phase_name,
            "status": next_game.state.status.value,
            "resolution": resolution_dict,
            # The phase had a deadline, which save_state spent with the phase.
            "deadline_spent": deadline_spent,
        }

    # -- draw / concede -----------------------------------------------------

    def active_powers(self, game_id: str) -> Optional[frozenset[str]]:
        """Powers still in the game: non-eliminated, with at least one unit.
        ``None`` if the game doesn't exist.

        The same population ``_draw_quorum`` computes for draw-vote quorum,
        exposed publicly so other majority-vote mechanisms (deadline-change
        proposals) use the identical definition of "who's still playing"
        rather than a second, driftable one.
        """
        game = self.load(game_id)
        if game is None:
            return None
        return self._draw_quorum(game, game_id)

    def _draw_quorum(self, game: Game, game_id: str, absent: frozenset[str] = frozenset()) -> frozenset[str]:
        """Powers that must vote yes for a draw: non-eliminated, with a unit, and
        not a civil-disorder dummy (W9) -- a dummy has nobody to vote. Nor is an
        ``absent`` power: the DAIDE listener's game passes the powers no DAIDE
        client holds (EK4), which play by civil disorder like a dummy."""
        return _quorum(game, self.dummy_powers(game_id) | absent)

    def dummy_powers(self, game_id: str) -> frozenset[str]:
        """Powers played by civil disorder in this game (W9); empty if none."""
        meta = self._repo.get_meta(game_id) or {}
        return frozenset(meta.get("dummy_powers") or ())

    # -- W10: auto-processing and wait flags ------------------------------------

    def set_auto_process(self, game_id: str, enabled: bool) -> None:
        game = self.load(game_id)
        if game is None:
            raise OrderError(f"game {game_id} not found")
        _require_active(game, game_id, "auto-processing can no longer be changed")
        self._repo.set_auto_process(game_id, enabled)

    def join_password_hash(self, game_id: str) -> Optional[str]:
        """W8: the private game's password hash (``None`` for an open game)."""
        return self._repo.get_join_password_hash(game_id)

    def set_join_password_hash(self, game_id: str, password_hash: Optional[str]) -> None:
        if not self.exists(game_id):
            raise OrderError(f"game {game_id} not found")
        self._repo.set_join_password_hash(game_id, password_hash)

    def latest_daide_game(self) -> Optional[tuple[str, dict[str, str]]]:
        """EK3: the DAIDE listener's game to resume after a restart -- the newest
        game marked ``daide``, with its ``{power: passcode verifier}`` -- or
        ``None`` when there is none or it is no longer active (an ended game is
        not resumed, and an older one is never picked over it)."""
        latest = self._repo.latest_daide_game()
        if latest is None or latest[1] != "active":
            return None
        return latest[0], latest[2]

    def set_daide_passcode(self, game_id: str, power: str, verifier: Optional[str]) -> None:
        """Record (or with ``None`` forget) ``power``'s DAIDE passcode verifier."""

        def change(current: dict[str, str]) -> dict[str, str]:
            current.pop(power, None)
            if verifier is not None:
                current[power] = verifier
            return current

        self._repo.modify_daide_passcodes(game_id, change)

    def wait_flags(self, game_id: str) -> frozenset[str]:
        """Powers whose players asked the table to wait this phase. A flag held
        by a power that has since left the game (DO1) is not one: nobody is
        waiting on it."""
        sj = self._repo.get_state_json(game_id)
        if sj is None:
            return frozenset()
        return self._live_wait_flags(self._repo.get_meta(game_id) or {}, state_from_dict(sj))

    def _live_wait_flags(self, meta: dict[str, Any], state: GameState) -> frozenset[str]:
        """``meta``'s stored flags less those of powers out of the game on
        ``state`` and of civil-disorder dummies: a dummy has nobody to lower a
        flag, so one stored for it would hold the table up for good."""
        flags = frozenset(meta.get("wait_flags") or ())
        if state.status is GameStatus.COMPLETED:
            return flags
        dummies = frozenset(meta.get("dummy_powers") or ())
        return flags - Game(map=self._map, state=state).eliminated_powers() - dummies

    def release_seat(self, game_id: str, power: str) -> dict[str, bool]:
        """Clear what ``power``'s player left behind this phase when their seat
        is vacated (a quit, an admin marking it inactive) or made a dummy: its
        wait flag and its draw vote. Each through its locked read-modify-write.
        The power's pending orders stay: a vacated seat's orders stand for
        the turn (and for whoever takes the seat). Returns which of the two
        were set (``{"waiting": ..., "draw_vote": ...}``).

        Removing a yes vote never completes a draw quorum, so nothing here can
        end the game."""
        power = power.upper()
        had: dict[str, bool] = {"waiting": False, "draw_vote": False}

        def unvote(votes: dict[str, str]) -> dict[str, str]:
            had["draw_vote"] = power in votes
            return {p: v for p, v in votes.items() if p != power}

        def unwait(flags: set[str]) -> set[str]:
            had["waiting"] = power in flags
            return flags - {power}

        self._repo.modify_draw_votes(game_id, unvote)
        self._repo.modify_wait_flags(game_id, unwait)
        return had

    def set_wait(self, game_id: str, power: str, waiting: bool) -> tuple[list[str], bool]:
        """Raise or lower ``power``'s wait flag. Returns the powers now waiting and
        whether this call changed the flag (decided on the locked row)."""
        game = self.load(game_id)
        if game is None:
            raise OrderError(f"game {game_id} not found")
        _require_active(game, game_id, "wait flags can no longer be changed")
        power = power.upper()
        if waiting and power in game.eliminated_powers():
            # DO1: its flag would hold up a table it is no longer at. Lowering one
            # stays allowed (it changes nothing the table waits on).
            raise PowerEliminatedError(
                f"{power} has been eliminated from game {game_id}; it cannot ask the table to wait"
            )
        changed = False

        def change(flags: set[str]) -> set[str]:
            nonlocal changed
            changed = (power in flags) != waiting
            return flags | {power} if waiting else flags - {power}

        flags = self._repo.modify_wait_flags(game_id, change, expected_phase_code=game.state.phase_name)
        out = game.eliminated_powers()
        return [p for p in flags if p not in out], changed

    def _demo_ai_orders(
        self,
        game_id: str,
        game: Game,
        pending: dict[str, list[str]],
        dummies: Optional[frozenset[str]] = None,
    ) -> dict[str, list[str]]:
        """In a demo game, orders for every dummy that has none: ``simple_ai``
        moves, seeded by game and phase so a replay of the same turn is the same
        turn. Other games' dummies submit nothing and play by civil disorder.
        They join the turn's order history like anyone's, so the player can see
        what the other powers did."""
        if (self._repo.get_meta(game_id) or {}).get("map_name") != DEMO_MAP_NAME:
            return {}
        kinds = kind_by_province_of(game.state)
        rng = random.Random(f"{game_id}:{game.state.phase_name}")  # game moves, not security
        ai: dict[str, list[str]] = {}
        for power in sorted(self.dummy_powers(game_id) if dummies is None else dummies):
            if power in pending:
                continue
            generated = generate_orders(self._map, game.state, power, rng)
            if generated:
                ai[power] = [format_order(o, kinds) for o in generated]
        return ai

    def ready_to_auto_process(self, game_id: str, absent: frozenset[str] = frozenset()) -> bool:
        """W10: auto-process is on, the game is running, every power with
        something to order this phase has submitted (dummies are never waited
        on, W9), and no one's wait flag is up. A flag held by a power that has
        left the game (DO1), or by a dummy, does not count: leaving a seat clears
        its flag (``release_seat``), and one stored before that holds up nothing.

        ``absent`` powers are not waited on either: the DAIDE listener's game
        passes the powers no DAIDE client holds (EK2), which play by civil
        disorder like a dummy."""
        meta = self._repo.get_meta(game_id)
        if meta is None or not meta.get("auto_process") or meta.get("status") != "active":
            return False
        if set(self.wait_flags(game_id)) - absent:
            return False
        status = self.orders_status(game_id)
        if status is None:
            return False
        return not [p for p in [*status["missing"], *status["incomplete"]] if p not in absent]

    def phase_needs_nobody(self, game_id: str) -> bool:
        """BV2: the game is running and in a retreat or adjustment phase in which
        no power but a civil-disorder dummy has anything to order (``orders_status``'
        ``active_powers`` is empty) -- say, a retreat phase whose only dislodged
        unit has nowhere to go. Such a phase is complete the moment it starts, and
        is processed at once whatever ``auto_process`` says. A movement phase never
        is: a table of dummies alone is not played on by itself."""
        meta = self._repo.get_meta(game_id)
        sj = self._repo.get_state_json(game_id)
        if meta is None or sj is None or meta.get("status") != "active":
            return False
        state = state_from_dict(sj)
        if state.phase_type is PhaseType.MOVEMENT:
            return False
        dummies = self.dummy_powers(game_id)
        return all(p in dummies for p in powers_with_orders_to_give(self._map, state))

    def set_dummy(self, game_id: str, power: str, dummy: bool) -> dict[str, Any]:
        """Make ``power`` a civil-disorder dummy, or open it again. Returns
        ``{"dummy_powers": [the new set], "ended": ...}``.

        Only a seat nobody holds can become a dummy; the caller checks who may do
        this (the game's creator, or an admin). A new dummy leaves the draw
        quorum, so the votes already cast may now be every one needed (BZ1); and
        if every power still in the game is then a dummy, nobody is left to play
        (BZ4). Either ends the game here, and ``ended`` is how (``ending``'s
        ``how``) when this call ended it, else ``None``. Raises ``OrderError`` for an
        unknown game or power, a held seat, or a change that would leave no
        human power at all; ``GameOverError`` on a finished game.
        """
        game = self.load(game_id)
        if game is None:
            raise OrderError(f"game {game_id} not found")
        _require_active(game, game_id, "civil-disorder powers can no longer be changed")
        power = power.upper()
        if power not in self._map.home_centers:
            raise OrderError(f"Unknown power {power}")

        def toggle(current: frozenset[str], holders: dict[str, Optional[int]]) -> list[str]:
            # Decided on the seats read under the game-row lock, which a join
            # takes too (CC3): a seat taken meanwhile is seen here, and a join
            # after this write sees the dummy.
            if dummy and holders.get(power) is not None:
                raise OrderError(f"{power} is held by a player; only an empty seat can be a dummy")
            changed = current | {power} if dummy else current - {power}
            return _check_dummy_set(sorted(changed), self._map)

        try:
            # Locked (CB1): applied to the set on the row, so two seats made
            # dummies at once both stay, and a game ended meanwhile is refused.
            updated = self._repo.modify_dummy_powers(game_id, toggle, refuse_completed=True)
        except StaleGameError:
            self._raise_if_ended(game_id, "civil-disorder powers can no longer be changed")
            raise
        return {"dummy_powers": updated, "ended": self._settle_after_leaving(game_id) if dummy else None}

    def _settle_after_leaving(self, game_id: str) -> Optional[str]:
        """After a power leaves play (a concession, a seat made a dummy): end
        the game if that left nobody to play against (``_end_if_last_standing``)
        or completed the draw quorum (``_end_if_draw_agreed``). Returns how it
        ended (``ending``'s ``how``) when this call ended it, else ``None``."""
        if self._end_if_last_standing(game_id) is not None:
            ending = self.ending(game_id)
            return ending["how"] if ending is not None else None
        try:
            agreed = self._end_if_draw_agreed(game_id)
        except StaleGameError:  # the game ended, or moved on, meanwhile
            return None
        return "draw" if agreed is not None else None

    def submit_draw_vote(
        self, game_id: str, power: str, vote: bool, absent: frozenset[str] = frozenset()
    ) -> dict[str, Any]:
        """Record ``power``'s yes/no draw vote for the current phase.

        Only yes-votes are stored (``vote=False`` removes any existing yes). If
        this vote completes quorum -- every non-eliminated power that still has
        a unit has now voted yes -- the game is immediately finalized as a draw
        (``Game.draw()``) and persisted via the same ``save_state`` path
        ``process_turn`` uses, no separate explicit "finalize" call required.

        ``changed`` says whether this call moved the power's vote: a repeated yes,
        or a withdrawal by a power that had not voted, changes nothing, and the
        route announces only a change.

        ``absent`` powers are left out of the quorum (``_draw_quorum``, EK4): in
        the DAIDE listener's game, the powers no DAIDE client holds.
        """
        game = self.load(game_id)
        if game is None:
            raise OrderError(f"game {game_id} not found")
        _require_active(game, game_id, "draw votes are no longer accepted")
        power = power.upper()
        if power in game.eliminated_powers():
            raise PowerEliminatedError(f"{power} has been eliminated from game {game_id}; it cannot vote on a draw")
        if power not in self._draw_quorum(game, game_id, absent):
            if power in absent:
                why = f"{power} is held by no client; it has nobody to vote on a draw"
            elif power in self.dummy_powers(game_id):
                why = f"{power} is a civil-disorder power; it has nobody to vote on a draw"
            else:
                why = f"{power} has no units on the board; only powers with pieces on the board vote on a draw"
            raise PowerNotVotingError(why)

        had_voted: list[bool] = []

        def cast(votes: dict[str, str]) -> dict[str, str]:
            had_voted.append(power in votes)
            others = {p: v for p, v in votes.items() if p != power}
            return {**others, power: "yes"} if vote else others

        try:
            votes = self._repo.modify_draw_votes(
                game_id, cast, expected_phase_code=game.state.phase_name, refuse_completed=True
            )
        except StaleGameError:
            self._raise_if_ended(game_id)
            raise
        changed = bool(had_voted) and had_voted[-1] != vote

        try:
            # ``expected_phase_code``: a turn processed after the vote was cast
            # (which cleared it) is the 409 the vote's own write would have been.
            agreed = self._end_if_draw_agreed(game_id, expected_phase_code=game.state.phase_name, absent=absent)
        except StaleGameError:
            self._raise_if_ended(game_id)
            raise
        if agreed is not None:
            drawn, required = agreed
            return {
                "status": "completed",
                "game_status": drawn.state.status.value,
                "winners": sorted(drawn.state.winners or ()),
                "votes": sorted(required),
                "required": sorted(required),
                "quorum_reached": True,
                "changed": changed,
            }

        required = self._draw_quorum(game, game_id, absent)
        yes = {p for p in votes if p in required}
        return {
            "status": "recorded",
            "phase": game.state.phase_name,
            "game_status": game.state.status.value,
            "votes": sorted(yes),
            "required": sorted(required),
            "quorum_reached": False,
            "changed": changed,
        }

    def end_draw_if_agreed(self, game_id: str, absent: frozenset[str]) -> Optional[list[str]]:
        """After ``absent`` grew (a DAIDE power released, EK4): end the game as a
        draw if the votes already cast are now the whole quorum. Returns the
        draw's sharers if this call ended it, else ``None``."""
        try:
            agreed = self._end_if_draw_agreed(game_id, absent=absent)
        except StaleGameError:  # the game ended meanwhile
            return None
        return sorted(agreed[0].state.winners or ()) if agreed is not None else None

    def _end_if_draw_agreed(
        self, game_id: str, *, expected_phase_code: Optional[str] = None, absent: frozenset[str] = frozenset()
    ) -> Optional[tuple[Game, frozenset[str]]]:
        """End the game as a draw if every power in the quorum (``_draw_quorum``)
        has voted yes; returns ``(drawn game, quorum)``, or ``None`` if the
        votes are short (or there is no quorum at all: only dummies are left).

        Every write that can complete a quorum calls it after its own write: a
        yes vote, and a concession or a dummy toggle, which shrink the quorum
        (BZ1). The board, the votes and the dummies are read and the draw
        written in one transaction on the locked row (``GameRepo.end_game_if``,
        CB1), so of two such writes at once the second to decide sees both, and
        no vote, concession or dummy can land between the decision and the
        write. ``refuse_completed`` lets only the first of two writes that both
        complete the quorum end the game, and announce it. ``absent`` powers are
        left out of the quorum, as in ``_draw_quorum``.

        Raises ``StaleGameError`` when the game has ended, or (given
        ``expected_phase_code``) has moved on to another phase."""
        agreed: list[tuple[Game, frozenset[str]]] = []

        def decide(
            stored: dict[str, Any], votes: dict[str, str], dummies: frozenset[str]
        ) -> Optional[tuple[dict[str, Any], str, str]]:
            game = Game(map=self._map, state=state_from_dict(stored))
            required = _quorum(game, dummies | absent)
            if not required or not required.issubset(votes):
                return None
            drawn = game.draw()
            agreed.append((drawn, required))
            return _ended_row(drawn)

        self._repo.end_game_if(
            game_id, decide, expected_phase_code=expected_phase_code, refuse_completed=True
        )  # clears pending orders and draw votes with it
        return agreed[-1] if agreed else None

    def _raise_if_ended(self, game_id: str, action: str = "draw votes are no longer accepted") -> None:
        """After a ``StaleGameError``: raise ``GameOverError`` (saying how the game
        ended and that ``action`` is refused) if a concurrent write finished the
        game, else return."""
        game = self.load(game_id)
        if game is not None:
            _require_active(game, game_id, action)

    def get_draw_votes(self, game_id: str, absent: frozenset[str] = frozenset()) -> Optional[dict[str, Any]]:
        """Who's voted yes to draw this phase, how many are needed, and whether
        quorum is already reached. ``None`` if the game does not exist.
        ``absent`` powers are left out of the quorum, as in ``_draw_quorum``."""
        game = self.load(game_id)
        if game is None:
            return None
        if game.state.status is GameStatus.COMPLETED and len(game.state.winners or ()) > 1:
            # The tally was cleared with the phase; the draw that ended the game
            # is its record: every sharer voted for it.
            sharers = sorted(game.state.winners or ())
            return {
                "phase": game.state.phase_name,
                "game_status": game.state.status.value,
                "required": sharers,
                "votes": sharers,
                "missing": [],
                "quorum_reached": True,
            }
        if game.state.status is GameStatus.COMPLETED:
            # Ended by a solo victory or the last power standing: no vote is
            # open, so none is required or missing.
            return {
                "phase": game.state.phase_name,
                "game_status": game.state.status.value,
                "required": [],
                "votes": [],
                "missing": [],
                "quorum_reached": False,
            }
        votes = self._repo.get_draw_votes(game_id)
        required = self._draw_quorum(game, game_id, absent)
        yes = {p for p in votes if p in required}
        return {
            "phase": game.state.phase_name,
            "game_status": game.state.status.value,
            "required": sorted(required),
            "votes": sorted(yes),
            "missing": sorted(required - yes),
            "quorum_reached": bool(required) and required.issubset(yes),
        }

    def concede(self, game_id: str, power: str) -> dict[str, Any]:
        """``power`` voluntarily leaves the game.

        Distinct from a draw: this does **not** end the game -- the remaining
        powers play on -- unless it leaves nobody to play against
        (``_end_if_last_standing``) or the draw votes already cast are now the
        whole quorum (``_end_if_draw_agreed``, BZ1). ``how`` says how the game
        ended (``ending``'s ``how``), ``None`` while it goes on;
        ``ended_game`` whether this call ended it. Removes all of ``power``'s units from the board **and
        releases its supply centers** (they become neutral, exactly like the
        unowned centers at game start, until someone occupies one at a Fall
        settle). Both halves matter: until ``v2.7.71`` only the units went, on
        the theory that the centers would sit "unclaimed" -- but ownership
        persists until a unit physically stands there, so at the next Winter
        the engine owed the conceded power ``centers - 0`` builds,
        ``orders_status`` waited on the player who had just quit, and
        ``BUILD A PAR`` walked them back into a game the web client had told
        them they could not undo leaving. With no units and no centers,
        ``Game.eliminated_powers()`` reports ``power`` eliminated at once.

        Written via ``GameRepo.modify_state_json`` (not ``save_state``):
        conceding mid-phase is not a phase transition, so it must not bump the
        turn counter or clear the *other* powers' already-submitted pending
        orders for this phase. The removal is applied to the board read from the
        locked row, not to the one loaded here: two powers conceding at once
        both loaded the same board, and the second write brought the first
        power's units and centres back.
        """
        game = self.load(game_id)
        if game is None:
            raise OrderError(f"game {game_id} not found")
        _require_active(game, game_id, "a power can no longer concede")
        power = power.upper()
        def refusal() -> str:
            # Conquered is not conceded: a power the adjudicator eliminated has
            # nothing to give up, and "already conceded" would be a lie.
            conquered = any(power in rec.get("eliminated", []) for rec in self.resolution_history(game_id).values())
            if conquered:
                return f"{power} has been eliminated; there is nothing to concede."
            return f"{power} has already conceded"

        if power in game.eliminated_powers():
            raise PowerEliminatedError(refusal())

        def without_power(current: dict[str, Any]) -> dict[str, Any]:
            state = state_from_dict(current)
            if power in Game(map=self._map, state=state).eliminated_powers():
                # The same power conceding twice at once: the first left already.
                raise PowerEliminatedError(refusal())
            return state_to_dict(
                replace(
                    state,
                    units=frozenset(u for u in state.units if u.power != power),
                    ownership={p: o for p, o in state.ownership.items() if o != power},
                    # Its dislodged units go too: left in place during a retreat
                    # phase they kept the power "missing" in ``orders_status`` --
                    # the table (and auto-process) waited on retreat orders from
                    # a player who had left.
                    dislodged=tuple(du for du in state.dislodged if du.power != power),
                )
            )

        try:
            new_state = state_from_dict(
                self._repo.modify_state_json(
                    game_id,
                    without_power,
                    expected_phase_code=game.state.phase_name,
                    refuse_completed=True,
                )
            )
        except StaleGameError:
            self._raise_if_ended(game_id, "a power can no longer concede")
            raise
        # The conceding power has nothing left to order, vote on or wait for
        # this phase.
        self.clear_orders(game_id, power)
        self._repo.modify_draw_votes(game_id, lambda votes: {p: v for p, v in votes.items() if p != power})
        self._repo.modify_wait_flags(game_id, lambda flags: flags - {power})

        eliminated = power in Game(map=self._map, state=new_state).eliminated_powers()
        how = self._settle_after_leaving(game_id)
        result: dict[str, Any] = {
            "status": "ok",
            "power": power,
            "game_status": new_state.status.value,
            "eliminated": eliminated,
            "winners": [],
            "ended_game": how is not None,
            "how": how,
        }
        # Two last powers conceding at once: the other request may have ended
        # the game in between, and this one must not report it as going on (nor
        # announce "the remaining powers play on").
        ended = self.load(game_id)
        if ended is not None and ended.state.status is GameStatus.COMPLETED:
            result["game_status"] = ended.state.status.value
            result["winners"] = sorted(ended.state.winners or ())
            if how is None:
                ending = self.ending(game_id)
                result["how"] = ending["how"] if ending is not None else None
        return result

    def _end_if_last_standing(self, game_id: str) -> Optional[Game]:
        """After a concession or a seat made a dummy, end the game if at most one
        power is not eliminated, or only dummies are (``_last_standing_end``,
        BL2/BL6/BZ4): the survivor wins alone, and otherwise the game ends
        without a winner. Returns the ended game, or ``None`` if the game goes
        on (or already ended).

        Decided and written like a draw, in one transaction on the locked row
        (``GameRepo.end_game_if``, CB1): two last powers conceding together
        leave no winner rather than crowning one who left, and a concession and
        a dummy toggle at once cannot each miss the other's write.
        """
        ended: list[Game] = []

        def decide(
            stored: dict[str, Any], _votes: dict[str, str], dummies: frozenset[str]
        ) -> Optional[tuple[dict[str, Any], str, str]]:
            end = self._last_standing_end(Game(map=self._map, state=state_from_dict(stored)), dummies)
            if end is None:
                return None
            ended.append(end)
            return _ended_row(end)

        self._repo.end_game_if(game_id, decide)
        return ended[-1] if ended else None

    def _last_standing_end(self, game: Game, dummies: frozenset[str]) -> Optional[Game]:
        """``game`` ended for want of opponents, or ``None`` if it goes on (or
        already ended). One power not eliminated wins alone; none left (the last
        powers conceded at the same moment) ends it with no winners
        (``winners`` empty, not ``None``), and so do several left that are all
        civil-disorder ``dummies`` (BZ4): nobody is left to play them on. A seat
        its player quit is not a dummy -- it can be taken again -- and keeps the
        game going. Like a draw, a direct state transition: the board and phase
        are kept as they are."""
        if game.state.status is GameStatus.COMPLETED:
            return None
        survivors = frozenset(self._map.home_centers) - game.eliminated_powers()
        if len(survivors) <= 1:
            return game.draw(survivors)
        if survivors <= dummies:
            return game.draw(frozenset())
        return None

    def ending(self, game_id: str) -> Optional[dict[str, Any]]:
        """How a finished game ended, ``None`` while it goes on (or for an
        unknown game): ``{"winners": [...], "how": ...}`` where ``how`` is
        ``"solo"`` (one winner holding ``VICTORY_CENTERS`` centres),
        ``"last_standing"`` (one winner, everyone else eliminated), ``"draw"``
        (several), ``"no_winner"`` (nobody was left) or ``"only_dummies"`` (no
        winner: the powers left are all civil-disorder dummies, BZ4)."""
        game = self.load(game_id)
        if game is None or game.state.status is not GameStatus.COMPLETED:
            return None
        winners = sorted(game.state.winners or ())
        if len(winners) > 1:
            how = "draw"
        elif not winners:
            left = frozenset(self._map.home_centers) - game.eliminated_powers()
            how = "only_dummies" if left else "no_winner"
        elif sum(1 for o in game.state.ownership.values() if o == winners[0]) >= VICTORY_CENTERS:
            how = "solo"
        else:
            how = "last_standing"
        return {"winners": winners, "how": how}

    def is_eliminated(self, game_id: str, power: str) -> bool:
        """Whether ``power`` is out of a game that is still being played: it
        conceded, or has no unit and no centre left. Such a power may no longer
        send press, vote, or have its seat taken (BL2). ``False`` once the game
        has ended, so the losers can still talk after it, and for an unknown game.
        """
        return power.upper() in self.eliminated_powers(game_id)

    def eliminated_powers(self, game_id: str) -> frozenset[str]:
        """The powers ``is_eliminated`` reports out: empty for an ended or unknown game."""
        game = self.load(game_id)
        if game is None or game.state.status is GameStatus.COMPLETED:
            return frozenset()
        return game.eliminated_powers()

    def out_powers(self, game_id: str) -> frozenset[str]:
        """The powers that are out of the board (conceded or no unit and no centre), also
        once the game has ended: ``eliminated_powers`` is empty then, so the losers can
        still talk, but the players list keeps marking who was out."""
        game = self.load(game_id)
        return frozenset() if game is None else game.eliminated_powers()

    def eliminated_in_turn(self, game_id: str, turn: int) -> list[str]:
        """The powers ``turn``'s processing eliminated (BS2), sorted: by conquest, not
        by conceding earlier. Empty for a turn processed before this was recorded."""
        return list(self.resolution_history(game_id).get(str(turn), {}).get("eliminated", []))

    # -- sandbox (stateless) ------------------------------------------------
    #
    # The web sandbox lets a player order every power on a scratch board and
    # step it through the phases. Nothing is stored: the client holds the
    # serialized ``GameState`` and sends it with every request, so each method
    # here validates it first (``sandbox_state``) -- it is untrusted input.

    def sandbox_opening(self) -> dict[str, Any]:
        """The serialized opening position (``state_to_dict`` shape)."""
        return state_to_dict(_initial_state(self._map))

    def sandbox_state(self, state_json: Any) -> GameState:
        """Parse a client-held board, refusing one this map cannot hold.

        Raises ``ValueError`` for a malformed payload, an unknown power or
        province, a unit where its kind cannot stand, two units in one
        province, or ownership of a non-centre -- the checks that keep a
        hand-edited board from reaching the adjudicator or the renderer.
        """
        if not isinstance(state_json, dict):
            raise ValueError("not a game state (expected an object)")
        try:
            state = state_from_dict(state_json)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise ValueError(f"not a game state ({type(e).__name__}: {e})") from e
        if not isinstance(state.year, int):
            raise ValueError("not a game state (year must be a number)")
        powers = frozenset(self._map.home_centers)
        provinces = self._map.provinces

        def check_unit(unit: Any, what: str) -> None:
            if unit.power not in powers:
                raise ValueError(f"{what} {unit}: unknown power {unit.power!r}")
            province = unit.location.province
            if province not in provinces:
                raise ValueError(f"{what} {unit}: unknown province {province!r}")
            if unit.kind is UnitKind.FLEET:
                if unit.location not in self._map.fleet_locations(province):
                    raise ValueError(f"{what} {unit}: a fleet cannot stand there")
            elif self._map.province_type(province) is ProvinceType.WATER:
                raise ValueError(f"{what} {unit}: an army cannot stand at sea")

        occupied: set[str] = set()
        for unit in state.units:
            check_unit(unit, "unit")
            if unit.province in occupied:
                raise ValueError(f"two units in {unit.province}")
            occupied.add(unit.province)
        dislodged_at: set[str] = set()
        for du in state.dislodged:
            check_unit(du.unit, "dislodged unit")
            if du.province in dislodged_at:
                raise ValueError(f"two dislodged units in {du.province}")
            dislodged_at.add(du.province)
            if du.attacker_origin is not None and du.attacker_origin not in provinces:
                raise ValueError(f"dislodged unit {du.unit}: unknown attacker origin {du.attacker_origin!r}")
            # The retreat phase trusts ``retreats`` as the legal set, so a
            # hand-made one could send an army to sea or onto another unit.
            legal = compute_retreat_options(self._map, du.unit, du.attacker_origin, occupied, state.contested)
            for loc in du.retreats:
                if loc not in legal:
                    raise ValueError(f"dislodged unit {du.unit}: {loc} is not a legal retreat")
        for province, owner in state.ownership.items():
            if province not in self._map.supply_centers or owner not in powers:
                raise ValueError(f"ownership {province}: {owner} is not a centre and a power")
        if not state.contested <= provinces or not (state.winners or frozenset()) <= powers:
            raise ValueError("unknown province or power in contested/winners")
        if state.phase_type is not PhaseType.RETREAT and state.dislodged:
            raise ValueError("dislodged units outside a retreat phase")
        return state

    def sandbox_view(self, state: GameState) -> dict[str, Any]:
        """``board_view`` plus the powers with something to order this phase."""
        return {
            "map_name": "standard",
            **board_view(state),
            "powers_to_order": sorted(powers_with_orders_to_give(self._map, state)),
        }

    def sandbox_orders(
        self, state: GameState, orders: dict[str, list[str]]
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Order]]]:
        """Validate every power's orders against ``state``, as ``submit_orders``
        would. Returns the per-power ``{order, ok, reason, notes}`` results and the
        accepted orders, parsed. Raises ``OrderError`` for an unknown power."""
        checks: dict[str, list[dict[str, Any]]] = {}
        parsed: dict[str, list[Order]] = {}
        for raw_power, strings in orders.items():
            power = raw_power.upper()
            if power not in self._map.home_centers:
                raise OrderError(f"Unknown power {raw_power}")
            results, accepted, _ = self._check_orders(state, power, strings)
            self._attach_notes(state, power, results, accepted)
            checks[power] = results
            if accepted:
                parsed[power] = [parse_order(s, power=power, map=self._map) for s in accepted]
        return checks, parsed

    def sandbox_adjudicate(self, state: GameState, orders: dict[str, list[str]]) -> dict[str, Any]:
        """Adjudicate ``orders`` on ``state`` and advance one phase, storing nothing.

        Illegal orders are reported in ``order_results`` and left out, exactly as
        a real turn leaves them out (their units hold; a missing adjustment is
        made by civil disorder). Returns the next board as ``state`` (to send
        back next time) and ``view``, and the ``resolution`` with each result's
        ``power`` and truthful ``order_str``. Raises ``GameOverError`` once the
        board's game has ended.
        """
        if state.status is GameStatus.COMPLETED:
            raise GameOverError("this board's game is over; start again to keep playing")
        game = Game(map=self._map, state=state)
        checks, parsed = self.sandbox_orders(state, orders)
        resolution, next_game = game.adjudicate([o for power_orders in parsed.values() for o in power_orders])
        resolution_dict = _resolution_dict(resolution, state)
        for r in resolution_dict["results"]:
            r["power"] = r["order"]["power"]
        return {
            "order_results": checks,
            "resolution": resolution_dict,
            "state": state_to_dict(next_game.state),
            "view": self.sandbox_view(next_game.state),
        }

    # -- views ------------------------------------------------------------

    def opening_view(self, map_name: str) -> dict[str, Any]:
        """The board a new game on ``map_name`` starts from, view-shaped for the
        renderer (turn 0 has no snapshot to read it back from)."""
        return {"map_name": map_name, **board_view(_initial_state(self._map))}

    def opening_snapshot(self) -> dict[str, Any]:
        """The turn-0 snapshot ``create_game`` records, shaped like a
        ``map_snapshots`` row (``phase_code``, ``state``, ``units``,
        ``supply_centers``): for games created before it was recorded, which
        all started from the same board."""
        state = _initial_state(self._map)
        return {"phase_code": state.phase_name, "state": state_to_dict(state), **_snapshot_board(state)}

    def view(self, game_id: str) -> Optional[dict[str, Any]]:
        """The clean, GameState-native API representation of a game."""
        sj = self._repo.get_state_json(game_id)
        if sj is None:
            return None
        meta = self._repo.get_meta(game_id) or {}
        state = state_from_dict(sj)
        players = self._repo.players(game_id)
        anonymous = bool(meta.get("anonymous"))
        if anonymous:
            # Which seats are held, never by whom (see api.shared.player_rows).
            players = {
                power: {**seat, "user_id": None, "seated": seat.get("user_id") is not None}
                for power, seat in players.items()
            }

        return {
            "game_id": str(game_id),
            "map_name": meta.get("map_name", "standard"),
            **board_view(state),
            "players": players,
            "dummy_powers": meta.get("dummy_powers") or [],
            "auto_process": bool(meta.get("auto_process")),
            "wait_flags": sorted(self._live_wait_flags(meta, state)),
            "private": bool(meta.get("private")),
            "anonymous": anonymous,
            "random_powers": bool(meta.get("random_powers")),
            # Who may end a turn early (clients show "Process turn" only to them).
            # Null in an anonymous game: this view is public, and a user id here
            # would name the creator. The creator learns it from is_creator in
            # GET /users/me/games.
            "created_by_user_id": None if anonymous else meta.get("created_by_user_id"),
        }

    def pending_orders_view(self, game_id: str) -> Optional[dict[str, list[str]]]:
        """Every power's pending orders for the current phase, truthfully re-lettered
        (``_humanize_orders``), or ``None`` for an unknown game.

        **Secret until the turn is processed**, so deliberately not part of
        ``view()``, which public routes return as is: a caller hands a player
        only their own power's list.
        """
        sj = self._repo.get_state_json(game_id)
        if sj is None:
            return None
        return self._humanize_orders(self._repo.get_pending_orders(game_id), state_from_dict(sj))

    def _humanize_orders(
        self, pending: dict[str, list[str]], state: GameState
    ) -> dict[str, list[str]]:
        """Rewrite stored order strings so unit letters match the board.

        Orders are stored via ``format_order``, which infers ``A``/``F`` from coast
        presence — so a fleet at a non-split-coast province is stored as ``A``. For
        display, reparse each order and reformat it against the current units so the
        letter is truthful. Anything that fails to reparse is left untouched.
        """
        kind_by_province = kind_by_province_of(state)
        out: dict[str, list[str]] = {}
        for power, strings in pending.items():
            display: list[str] = []
            for s in strings:
                try:
                    order = parse_order(s, power=power.upper(), map=self._map)
                    display.append(format_order(order, kind_by_province))
                except OrderParseError:
                    display.append(s)
            out[power] = display
        return out

    def pending_orders_parsed(self, game_id: str) -> dict[str, list[Any]]:
        """Current pending orders as parsed ``Order`` objects, keyed by power.

        Ill-formed stored orders are skipped (they were validated at submit time, so
        this is defensive). Used by the orders-map renderer.
        """
        out: dict[str, list[Any]] = {}
        for power, strings in self._repo.get_pending_orders(game_id).items():
            orders: list[Any] = []
            for s in strings:
                try:
                    orders.append(parse_order(s, power=power.upper(), map=self._map))
                except OrderParseError:
                    continue
            if orders:
                out[power] = orders
        return out

    def last_resolution(self, game_id: str) -> Optional[dict[str, Any]]:
        """The most recent adjudication result (``resolution_to_dict``), or ``None``."""
        return self._repo.get_last_resolution(game_id)

    def last_resolution_view(self, game_id: str) -> Optional[dict[str, Any]]:
        """The most recent adjudication result, decorated so a client can answer
        "what happened to my orders?" without re-deriving adjudication.

        Passes the canonical ``resolution_to_dict`` shape (``engine.serialization``)
        through unchanged and adds one convenience field per result: a flattened
        ``power`` (already nested inside ``order``, but tedious to dig out per
        result). ``order_str`` is truthful (a fleet renders as ``F`` even at a
        non-split-coast province) because ``process_turn`` already computed it
        against the pre-adjudication board and persisted it onto each result --
        ``Game.history`` does not survive a ``GameRepo`` round-trip
        (``state_to_dict``/``state_from_dict`` only cover ``GameState``, not
        ``Game``), so that board is unrecoverable here and must be captured at
        adjudication time instead. Only a resolution persisted before this fix
        would lack it; that falls back to ``format_order`` without a board map,
        which is round-trip safe but can print a fleet as ``A`` -- see
        ``format_order``'s docstring. Returns ``None`` if the game doesn't exist;
        ``{"results": []}`` if it exists but no turn has been processed yet.
        """
        if not self.exists(game_id):
            return None
        resolution = self._repo.get_last_resolution(game_id)
        if resolution is None:
            return {"results": []}
        view: dict[str, Any] = {"results": _decorated_results(resolution)}
        # Which centres changed hands (stored by process_turn, BW1): the Fall turn's, so a
        # winter player sees why they owe a disband or a build. Absent when none did.
        if resolution.get("centres"):
            view["centres"] = resolution["centres"]
        movement = self._movement_before_retreat(game_id, resolution)
        if movement is not None:
            view["movement"] = {"results": _decorated_results(movement)}
        return view

    def _movement_before_retreat(
        self, game_id: str, last: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """The movement phase's resolution when ``last`` is the retreat phase that
        followed it (BR3), else ``None``. The retreat results alone cannot say why a
        power has builds or disbands; the movement ones can. A retreat resolution is
        recognised by the ``phase`` stored with it (``_resolution_dict``); a
        resolution stored before that was recorded falls back to its content."""
        results = last.get("results", [])
        if not _is_retreat_resolution(last):
            return None
        history = self._repo.get_resolution_history(game_id)
        turns = sorted(int(k) for k in history)
        if len(turns) < 2 or history[str(turns[-1])].get("results") != results:
            return None
        previous = history[str(turns[-2])]
        if turns[-2] != turns[-1] - 1 or not any(
            r["order"]["type"] in _MOVEMENT_ORDER_TYPES for r in previous.get("results", [])
        ):
            return None
        return previous

    def order_history(self, game_id: str) -> dict[str, dict[str, list[str]]]:
        """Per-turn submitted-order history ``{turn: {power: [order_str]}}``."""
        return self._repo.get_order_history(game_id)

    def resolution_history(self, game_id: str) -> dict[str, dict[str, Any]]:
        """Per-turn adjudication results ``{turn: resolution_dict}``.

        The outcome half of ``order_history``: what each submitted order actually
        did. A turn processed before resolutions were kept is left out.
        """
        return self._repo.get_resolution_history(game_id)

    def resolution_history_view(self, game_id: str) -> dict[str, dict[str, Any]]:
        """``resolution_history`` with every result decorated like ``last_resolution_view``
        (flattened ``power``, ``order_str``, ``reason``), so a client renders an earlier
        turn exactly as it renders the last one. Each turn keeps its ``phase`` code."""
        return {
            turn: {**resolution, "results": _decorated_results(resolution)}
            for turn, resolution in self.resolution_history(game_id).items()
        }

    def unordered_powers(self, game_id: str, seated: Iterable[str]) -> Optional[dict[str, Any]]:
        """The last processed turn's seated, non-dummy powers that took part in it
        (a result of theirs) yet have no orders in its order history:
        ``{"phase_type": "M", "powers": ["AUSTRIA"]}``, ``phase_type`` the letter
        ending the resolution's stored phase (M, R or A). ``None`` when every such
        power ordered, or for a resolution stored without its phase."""
        history = self.resolution_history(game_id)
        if not history:
            return None
        turn = str(max(int(k) for k in history))
        stored = history[turn]
        phase = str(stored.get("phase") or "")
        if phase[-1:] not in ("M", "R", "A"):
            return None
        ordered = {str(p).upper() for p, orders in self.order_history(game_id).get(turn, {}).items() if orders}
        # Only a power that could have ordered counts: a movement turn gives every unit
        # a hold; a retreat turn, a unit with somewhere to go (a trapped one's disband
        # is not ``civil_disorder``); an adjustment, a disband it was short of or a
        # build it could have made (a build with no free home centre is no lapse).
        if phase[-1] == "M":
            took_part = {str(r["order"]["power"]).upper() for r in stored.get("results", [])}
        elif phase[-1] == "R":
            took_part = {str(r["order"]["power"]).upper() for r in stored.get("results", []) if r.get("civil_disorder")}
        else:
            took_part = {str(p).upper() for p in self.civil_disorder_disbands(game_id, int(turn))} | {
                str(p).upper() for p in self.waived_builds(game_id, int(turn))
            }
        dummies = {str(p).upper() for p in self.dummy_powers(game_id)}
        powers = sorted((took_part & {str(p).upper() for p in seated}) - dummies - ordered)
        return {"phase_type": phase[-1], "powers": powers} if powers else None

    def civil_disorder_disbands(self, game_id: str, turn: int) -> dict[str, list[str]]:
        """The units ``turn``'s adjustment removed by civil disorder (BD5), per power:
        ``{power: ["F KIE", "A MUN"]}``, in removal order. Empty when the turn had none
        (or is not in ``resolution_history``)."""
        results = self.resolution_history(game_id).get(str(turn), {}).get("results", [])
        out: dict[str, list[str]] = {}
        for r in results:
            # A retreat phase's civil-disorder disband keeps the retreats it had; an
            # adjustment's never has any (``retreat_disbands`` tells that one).
            if r.get("civil_disorder") and not r.get("retreat_options"):
                out.setdefault(r["order"]["power"], []).append(_order_str(r).removeprefix("D "))
        return out

    def waived_builds(self, game_id: str, turn: int) -> dict[str, tuple[int, bool]]:
        """Builds ``turn``'s adjustment waived without the power asking (BO2, BP1), per
        power: ``{"FRANCE": 2}``. That is its unused builds (it sent no orders, or
        ordered fewer builds than it was owed) less its explicit ``WAIVE`` orders,
        which are its choice. Only builds the power could have made count: a build
        with no free home centre is waived whatever it ordered. A civil-disorder
        dummy owes no one an explanation. Empty for any other turn."""
        results = self.resolution_history(game_id).get(str(turn), {}).get("results", [])
        ordered = self.order_history(game_id).get(str(turn), {})
        waives: dict[str, int] = {}
        for r in results:
            if r["order"]["type"] == "WAIVE":
                waives[r["order"]["power"]] = waives.get(r["order"]["power"], 0) + 1
        sj = self._repo.get_state_json(game_id)
        if not waives or sj is None:
            return {}
        state = state_from_dict(sj)
        dummies = self.dummy_powers(game_id)
        out: dict[str, tuple[int, bool]] = {}
        for power, n in sorted(waives.items()):
            if power in dummies:
                continue
            explicit = sum(1 for o in ordered.get(power, []) if o.strip().upper() == "WAIVE")
            # The board is the post-adjustment one: the home centres still free are those
            # the power could have built on and did not (each build took one).
            free = len({b.location.province for b in legal_builds(power, state, self._map)})
            unused = min(n, free) - explicit
            if unused > 0:
                out[power] = (unused, bool(ordered.get(power)))
        return out

    def chosen_waives(self, game_id: str, turn: int) -> dict[str, int]:
        """Builds each power waived itself in ``turn``'s adjustment, with explicit
        ``WAIVE`` orders (CL1): ``{"FRANCE": 1}``. Builds waived without the power's
        asking are ``waived_builds``. Empty for any other turn."""
        ordered = self.order_history(game_id).get(str(turn), {})
        out: dict[str, int] = {}
        for power, orders in sorted(ordered.items()):
            n = sum(1 for o in orders if o.strip().upper() == "WAIVE")
            if n:
                out[power] = n
        return out

    def retreat_disbands(self, game_id: str, turn: int) -> dict[str, list[str]]:
        """Why ``turn``'s retreat phase removed units their power did not choose to
        disband (BJ1), one sentence per unit, per power::

            {"FRANCE": ["A MAR's retreat to PIE bounced (FRANCE and ITALY both
                         retreated there): it was disbanded."],
             "RUSSIA": ["A WAR got no retreat order, so it was disbanded."]}

        A bounced retreat is a ``RETREAT`` result ``BOUNCE``; an unordered unit with
        somewhere to go is the ``civil_disorder`` disband that carries its
        ``retreat_options``. Empty for any other turn."""
        results = self.resolution_history(game_id).get(str(turn), {}).get("results", [])
        bounced = [r for r in results if r["order"]["type"] == "RETREAT" and r["result"] == "BOUNCE"]
        powers_by_dest: dict[str, list[str]] = {}
        for r in bounced:
            powers_by_dest.setdefault(r["order"]["dest"].split("/")[0], []).append(r["order"]["power"])
        out: dict[str, list[str]] = {}
        for r in results:
            power = r["order"]["power"]
            if r in bounced:
                unit, _, dest = _order_str(r).partition(" R ")
                who = powers_by_dest[r["order"]["dest"].split("/")[0]]
                if len(set(who)) == 1:
                    there = f"{power} retreated {len(who)} units there"
                else:
                    names = sorted(set(who))
                    both = "both" if len(names) == 2 else "all"
                    there = f"{', '.join(names[:-1])} and {names[-1]} {both} retreated there"
                out.setdefault(power, []).append(f"{unit}'s retreat to {dest} bounced ({there}): it was disbanded.")
            elif r.get("civil_disorder") and r.get("retreat_options"):
                unit = _order_str(r).removeprefix("D ")
                out.setdefault(power, []).append(f"{unit} got no retreat order, so it was disbanded.")
        return out

    def starting_units(self, game_id: str, turn: int) -> dict[str, list[tuple[str, bool]]]:
        """Per power, ``("A MUN", dislodged)`` for each unit ``turn`` started with: its
        results list every unit that took part, so a unit the turn dislodged (and
        disbanded, if it had nowhere to go) is still here, unlike on the board
        after it. Empty for a turn not in ``resolution_history``."""
        out: dict[str, list[tuple[str, bool]]] = {}
        for r in self.resolution_history(game_id).get(str(turn), {}).get("results", []):
            unit = " ".join(_order_str(r).split()[:2])  # "A MUN" from "A MUN - BUR"
            out.setdefault(str(r["order"]["power"]).upper(), []).append((unit, bool(r.get("dislodged"))))
        return out

    def turn_outcomes(self, game_id: str, turn: int) -> dict[str, list[str]]:
        """What ``turn`` did to each power's own units (BW1), one sentence per order,
        then the power's centre changes, for the turn-processed DM::

            {"FRANCE": ["A PAR - BUR bounced.", "A MAR held (no order).",
                        "Centres: +BEL, -SPA (now 5)."]}

        Lines in the order the player submitted the orders (a unit re-ordered counts
        at its latest submission), then the units the engine ordered for them, by
        province; a power that ordered none of its several units
        gets one line ("No orders, so F BRE, A MAR and A PAR held."). Leaves out
        what another notice of the same DM already says: a bounced or unordered
        retreat disband (``retreat_disbands``), a civil-disorder disband, a trapped
        unit's disband, and waives (``waived_builds`` tells those the power did not
        choose). Empty for a turn not in ``resolution_history``."""
        stored = self.resolution_history(game_id).get(str(turn), {})
        results = stored.get("results", [])
        out: dict[str, list[str]] = {}
        idle: dict[str, list[str]] = {}  # units that held for want of any order
        ordered = self.order_history(game_id).get(str(turn), {})
        rank = {
            (power, _ordered_province(s)): i
            for power, strings in ordered.items()
            for i, s in enumerate(strings)
        }

        def sort_key(r: dict[str, Any]) -> tuple[int, str]:
            province = str(r["order"].get("unit") or r["order"].get("location") or "").split("/")[0]
            # The power's own orders first, as submitted; what the engine made up after.
            return rank.get((r["order"]["power"], province), len(rank)), province

        for r in sorted(results, key=sort_key):
            line = _outcome_line(r, results)
            if line is not None:
                out.setdefault(r["order"]["power"], []).append(line)
                if line.endswith(" held (no order)."):
                    idle.setdefault(r["order"]["power"], []).append(line.removesuffix(" held (no order)."))
        for power, units in idle.items():
            if len(units) > 1 and len(units) == len(out[power]):
                # A power that ordered nothing: one line, not one per unit.
                out[power] = [f"No orders, so {', '.join(units[:-1])} and {units[-1]} held."]
        for power, change in stored.get("centres", {}).items():
            signed = [f"+{p}" for p in change["gained"]] + [f"-{p}" for p in change["lost"]]
            out.setdefault(power, []).append(f"Centres: {', '.join(signed)} (now {change['count']}).")
        return out

    def orders_status(self, game_id: str) -> Optional[dict[str, Any]]:
        """Where each power stands on its orders for the current phase. ``None``
        if the game doesn't exist.

        ``active_powers`` is phase-shaped (``powers_with_orders_to_give``, minus
        civil-disorder dummies): in a retreat phase only powers with a dislodged
        unit that has somewhere to retreat are expected to act (a unit that can
        only disband needs no order: the engine disbands it), in an adjustment phase only powers with a build
        or disband to make. Every active power is in exactly one of
        ``submitted`` (it has at least one stored order this phase) or
        ``missing`` (none yet -- an empty stored list, which is what a batch of
        nothing but refused orders leaves, still has nothing in it).
        ``nothing_to_do`` is every other power still in the game (a unit or a
        centre) that is not a dummy: no order is due from it, so it is neither
        submitted nor waited on. ``incomplete`` is the part of ``submitted``
        that has not yet ordered everything that must act."""
        sj = self._repo.get_state_json(game_id)
        if sj is None:
            return None
        state = state_from_dict(sj)
        pending = self._repo.get_pending_orders(game_id)
        # A civil-disorder dummy (W9) is never waited on: it submits nothing and
        # the engine plays it by the civil-disorder rules.
        dummies = self.dummy_powers(game_id)
        active_powers = sorted(p for p in powers_with_orders_to_give(self._map, state) if p not in dummies)
        submitted = [p for p in active_powers if pending.get(p)]
        alive = {u.power for u in state.units} | set(state.ownership.values())
        meta = self._repo.get_meta(game_id) or {}
        # EL4: in an adjustment phase, what each active power owes ("build": n, capped
        # at its free home centres, or "disband": n); {} in any other phase.
        owed: dict[str, dict[str, int]] = {}
        if state.phase_type is PhaseType.ADJUSTMENT:
            for p in active_powers:
                n = adjustments_owed(self._map, state, p)
                is_build = len(state.centers_of(p)) > len(state.units_of(p))
                owed[p] = {"build" if is_build else "disband": n}
        return {
            "phase": state.phase_name,
            "active_powers": active_powers,
            "owed": owed,
            "submitted": submitted,
            "missing": [p for p in active_powers if p not in submitted],
            "nothing_to_do": sorted(alive - set(active_powers) - set(dummies)),
            # Submitted something, but not an order for everything that must act.
            "incomplete": [p for p in submitted if not self._orders_complete(p, state, pending[p])],
            # W10: who asked to wait, and whether the turn runs by itself.
            "waiting": sorted(self._live_wait_flags(meta, state)),
            "auto_process": bool(meta.get("auto_process")),
        }

    def phase_duties(self, game_id: str) -> Optional[dict[str, Any]]:
        """What each power has to order in the current phase, for the turn
        notification. ``None`` for an unknown game.

        Returns ``{"phase": "F1901R", "phase_type": "RETREAT", "duties": {...}}``
        where ``duties`` has one key per power in ``powers_with_orders_to_give``
        other than a civil-disorder dummy (the set ``orders_status`` waits on):

        - RETREAT: ``{"retreats": [{"unit": "A BUR", "options": ["BEL", "PIC"]}]}``,
          the options being ``DislodgedUnit.retreats`` as the adjudicator computed
          them (``compute_retreat_options``), not recomputed here;
        - ADJUSTMENT: ``{"build": n, "waived": m, "sites": ["MAR", "PAR"]}`` (the free home
          centres) or ``{"disband": n}``, ``n``
          from ``adjustments_owed`` and ``m`` the builds the centre count allows
          but no free home centre can take;
        - MOVEMENT: ``{}``.

        ``forced_disbands`` (``{power: ["F ANK"]}``) names, in a retreat phase,
        each dislodged unit with no retreat whose power is *not* in ``duties``:
        it owes no order (BJ2), but its player is still told the unit is lost.
        Empty in any other phase, and for a dummy.

        ``waived_builds`` (``{power: n}``) names, in an adjustment phase, each power owed
        ``n`` builds that has no free home centre to put one on, so is not in ``duties``
        (CA2): its player is told the builds are waived. Empty in any other phase, and
        for a dummy.
        """
        sj = self._repo.get_state_json(game_id)
        if sj is None:
            return None
        state = state_from_dict(sj)
        duties: dict[str, dict[str, Any]] = {}
        # A civil-disorder dummy (W9) is played by the engine; nobody waits on it.
        dummies = self.dummy_powers(game_id)
        for power in sorted(p for p in powers_with_orders_to_give(self._map, state) if p not in dummies):
            if state.phase_type is PhaseType.RETREAT:
                duties[power] = {
                    "retreats": [
                        {"unit": f"{du.kind.value} {du.location}", "options": [str(loc) for loc in du.retreats]}
                        for du in sorted(state.dislodged, key=lambda d: str(d.location))
                        if du.power == power
                    ]
                }
            elif state.phase_type is PhaseType.ADJUSTMENT:
                delta = len(state.centers_of(power)) - len(state.units_of(power))
                owed = adjustments_owed(self._map, state, power)
                if delta > 0:
                    sites = sorted({b.location.province for b in legal_builds(power, state, self._map)})
                    duties[power] = {"build": owed, "waived": delta - owed, "sites": sites}
                else:
                    duties[power] = {"disband": owed}
            else:
                duties[power] = {}
        unbuildable: dict[str, int] = {}
        if state.phase_type is PhaseType.ADJUSTMENT:
            for power in sorted(set(state.ownership.values()) - set(duties) - dummies):
                delta = len(state.centers_of(power)) - len(state.units_of(power))
                if delta > 0:
                    unbuildable[power] = delta
        forced: dict[str, list[str]] = {}
        for du in sorted(state.dislodged, key=lambda d: str(d.location)):
            if du.power not in duties and du.power not in dummies:
                forced.setdefault(du.power, []).append(f"{du.kind.value} {du.location}")
        return {
            "phase": state.phase_name,
            "phase_type": state.phase_type.value,
            "duties": duties,
            "forced_disbands": forced,
            "waived_builds": unbuildable,
        }

    def meta(self, game_id: str) -> Optional[dict[str, Any]]:
        """The game's denormalized row fields -- ``map_name``, ``phase_code``,
        ``status``, ``deadline``, ``phase_length_seconds``, ``deadline_schedule``, ``phase_started_at``,
        ``current_turn`` -- without loading or parsing the board.

        For callers that need scheduling or bookkeeping facts rather than game
        state (the post-turn path, the deadline scheduler).
        """
        return self._repo.get_meta(game_id)

    def state_json(self, game_id: str) -> Optional[dict[str, Any]]:
        """The raw serialized ``GameState`` (``engine.serialization.state_to_dict``
        shape), for callers that need to persist it verbatim (e.g. snapshots)
        rather than the view shape from ``view()``."""
        return self._repo.get_state_json(game_id)

    def import_histories(
        self,
        game_id: str,
        *,
        order_history: Optional[dict[str, Any]] = None,
        resolution_history: Optional[dict[str, Any]] = None,
        current_turn: Optional[int] = None,
        last_resolution: Optional[dict[str, Any]] = None,
    ) -> None:
        """Restore per-turn histories onto an imported game (see ``routes/archive.py``)."""
        self._repo.set_histories(
            game_id,
            order_history=order_history,
            resolution_history=resolution_history,
            current_turn=current_turn,
            last_resolution=last_resolution,
        )

    def restore_snapshot(
        self, game_id: str, state_json: dict[str, Any], phase_code: str, *, turn: Optional[int] = None
    ) -> None:
        """Roll a game's live state back to a previously captured snapshot.

        Validates that ``state_json`` actually parses as a ``GameState`` before
        writing it -- raises ``ValueError`` on a malformed payload rather than
        leaving the game in a state ``load()`` can't read back. Also clears
        pending orders (see ``GameRepo.restore_state``): whatever was pending was
        submitted against the phase being discarded. ``turn``, the snapshot's
        turn number, rewinds the turn counter and the per-turn histories with
        the board (``GameRepo.restore_state``). ``phase_code`` must be the
        board's own phase: the denormalised column is what every later write's
        ``expected_phase_code`` is checked against, so a mismatch would make the
        game unprocessable (409 on every turn) -- ``ValueError`` instead.
        """
        self.check_state_json(state_json)
        actual = self.state_phase(state_json)
        if phase_code != actual:
            raise ValueError(f"phase_code {phase_code!r} does not match the board's phase {actual!r}")
        self._repo.restore_state(game_id, state_json, phase_code=phase_code, turn=turn)

    @staticmethod
    def check_state_json(state_json: dict[str, Any]) -> None:
        """Raise ``ValueError`` unless ``state_json`` parses as a ``GameState``.

        ``state_from_dict`` reports a missing field as ``KeyError`` and a wrongly
        typed one as ``TypeError``; callers only need to know the payload is bad.
        """
        if not isinstance(state_json, dict):
            raise ValueError(f"not a game state (a {type(state_json).__name__}, not an object)")
        try:
            state_from_dict(state_json)
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"not a game state ({type(e).__name__}: {e})") from e

    @classmethod
    def state_phase(cls, state_json: dict[str, Any]) -> str:
        """The phase code (``F1901M``) of a serialized board; ``ValueError`` (as
        ``check_state_json``) unless it parses."""
        cls.check_state_json(state_json)
        return state_from_dict(state_json).phase_name


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _initial_state(map: MapData) -> GameState:
    return GameState(
        year=map.start_year,
        season=map.start_season,
        phase_type=PhaseType.MOVEMENT,
        units=map.starting_units,
        ownership=dict(map.initial_ownership),
    )


def _plural(n: int, noun: str, nouns: Optional[str] = None) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {nouns or noun + 's'}"


def _refuse_surplus(
    results: list[dict[str, Any]],
    n_accepted: int,
    room: int,
    n_stored: int,
    state: GameState,
    power: str,
    slots: int,
) -> None:
    """Refuse the accepted adjustment orders past ``room`` (``keep_stored``).

    The accepted orders and the accepted, not superseded, results are parallel.
    Each refused result gets the count reason ``_check_orders`` gives one
    over-long submission (``"AUSTRIA has 1 build; 2 builds/waives submitted"``),
    the stored orders counted too.
    """
    if n_accepted <= room:
        return
    live = [i for i, r in enumerate(results) if r["ok"] and "superseded_by" not in r]
    n = n_stored + n_accepted
    if len(state.units_of(power)) > len(state.centers_of(power)):
        reason = f"{power} has {_plural(slots, 'disband')}; {_plural(n, 'disband')} submitted"
    else:
        reason = f"{power} has {_plural(slots, 'build')}; {_plural(n, 'build/waive', 'builds/waives')} submitted"
    for i in live[room:]:
        results[i] = {"order": results[i]["order"], "ok": False, "reason": reason}


def _report_replaced(
    results: list[dict[str, Any]],
    dropped: list[str],
    state: GameState,
    power: str,
    slots: int,
    swapped: Sequence[tuple[str, str]] = (),
) -> None:
    """Tell the player which stored adjustment orders the new ones pushed out.

    A merged build (or disband) past the power's count makes ``_make_room``
    drop the oldest stored one, and nobody said so: a second
    ``/order BUILD A PAR`` silently undid ``BUILD F BRE``. Each accepted result
    that displaced something gains ``replaced`` (the stored orders, in stored
    form) and ``note`` (``"replaced BUILD F BRE (you may build 1)"``); the
    dropped orders go to the accepted new orders in order, any surplus to the
    last. Results that displaced nothing are left as they were.

    ``swapped`` holds ``(new stored order, old stored order)`` for each stored
    order a new one for the same build site or unit replaced (``BUILD F NAP`` over
    ``BUILD A NAP``): that result names it in ``replaced`` first.
    """
    accepted = [r for r in results if r["ok"] and "superseded_by" not in r]
    if not accepted:
        return
    for new, old in swapped:
        for r in accepted:
            if r.get("stored") == new:
                r.setdefault("replaced", []).append(old)
                break
    if not dropped and not swapped:
        return
    for i, old in enumerate(dropped):
        accepted[min(i, len(accepted) - 1)].setdefault("replaced", []).append(old)
    disbanding = len(state.units_of(power)) > len(state.centers_of(power))
    allowance = f"you must disband {slots}" if disbanding else f"you may build {slots}"
    for r in accepted:
        if r.get("replaced"):
            r["note"] = f"replaced {' and '.join(r['replaced'])} ({allowance})"


def _order_key(order: Order) -> Optional[str]:
    """The province an order is "for": its unit's, or a build's site. Two
    orders with the same key cannot both stand -- the later replaces the
    earlier when merging. ``WAIVE`` has none (a power may waive several)."""
    if isinstance(order, Waive):
        return None
    if isinstance(order, Build):
        return order.location.province
    return order.unit.province  # type: ignore[attr-defined]


def _with_board_coasts(order: Order, state: GameState) -> Order:
    """``order`` with every unit it names placed on the coast that unit stands on.

    A fleet on a split-coast province may be ordered without its coast
    (``F STP - BOT`` for the fleet at ``STP/SC``): validation and adjudication
    match units by province, so the order is valid. It was stored as written,
    and the pending orders, the resolution's ``order_str`` and the order history
    all showed ``F STP - BOT``. Filling in the board's coast makes them show the
    unit the order moves, the same whether or not the player typed the coast.
    A coast the player did name is kept: validation has already refused a wrong
    one for the ordered unit. Destinations are untouched.
    """
    if isinstance(order, (Build, Waive)):
        return order

    def on_board(loc: Location, dislodged: bool = False) -> Location:
        if loc.coast is not None:
            return loc
        if dislodged:
            du = state.dislodged_at(loc.province)
            unit = du.unit if du is not None else None
        else:
            unit = state.unit_at(loc.province)
        return unit.location if unit is not None else loc

    in_retreat = state.phase_type is PhaseType.RETREAT
    order = replace(order, unit=on_board(order.unit, dislodged=in_retreat))  # type: ignore[attr-defined]
    if isinstance(order, SupportHold):
        return replace(order, target=on_board(order.target))
    if isinstance(order, SupportMove):
        return replace(order, origin=on_board(order.origin))
    return order


def _quorum(game: Game, dummies: frozenset[str]) -> frozenset[str]:
    """Powers that must vote yes for a draw: non-eliminated, with a unit, and
    not a civil-disorder dummy (W9)."""
    eliminated = game.eliminated_powers()
    return frozenset(p for p in powers_on_board(game.state) if p not in eliminated and p not in dummies)


def _ended_row(ended: Game) -> tuple[dict[str, Any], str, str]:
    """What ``GameRepo.end_game_if`` writes for a game that just ended."""
    return state_to_dict(ended.state), ended.state.phase_name, ended.state.status.value.lower()


def _check_dummy_set(powers: list[str], map_data: Optional[MapData] = None) -> list[str]:
    """Normalize a dummy set and refuse one that leaves no human power (W9)."""
    known = frozenset((map_data or load_standard_map()).home_centers)
    normalized = sorted({p.upper() for p in powers})
    unknown = [p for p in normalized if p not in known]
    if unknown:
        raise OrderError(f"Unknown power(s): {', '.join(unknown)}")
    if len(normalized) >= len(known):
        raise OrderError("At least one power must be left for a human player")
    return normalized


def _require_active(
    game: Game, game_id: str, action: str = "nothing more can be changed"
) -> None:
    """Refuse a write once the game is over.

    Every write path (orders, turn processing, draw votes, concession) used to
    go straight through on a COMPLETED game: orders were accepted and shown as
    pending, ``process_turn`` "succeeded" with an empty resolution -- and the
    route around it then snapshotted, reset the deadline and DMed every player
    "turn processed" each time -- a draw vote was "recorded", and a concession
    removed the power's units from the *final* board.
    """
    if game.state.status is GameStatus.COMPLETED:
        winners = sorted(game.state.winners or ())
        outcome = (
            f"won by {winners[0]}" if len(winners) == 1
            else f"drawn between {', '.join(winners)}" if winners
            else "over"
        )
        raise GameOverError(f"Game {game_id} is {outcome}; {action}")


_MOVEMENT_ORDER_TYPES = frozenset({"HOLD", "MOVE", "SUPPORT_HOLD", "SUPPORT_MOVE", "CONVOY"})


def _is_retreat_resolution(resolution: dict[str, Any]) -> bool:
    """Whether ``resolution`` adjudicated a retreat phase: by its stored ``phase``
    (``S1901R``), else (older rows) by content, which cannot tell an all-disband
    retreat from an adjustment and so misses it."""
    phase = resolution.get("phase")
    if phase:
        return str(phase).endswith("R")
    results = resolution.get("results", [])
    types = {r["order"]["type"] for r in results}
    if types & (_MOVEMENT_ORDER_TYPES | {"BUILD", "WAIVE"}):
        return False
    return "RETREAT" in types


def _decorated_results(resolution: dict[str, Any]) -> list[dict[str, Any]]:
    """A stored resolution's results with the flattened ``power`` and a ``order_str``."""
    results: list[dict[str, Any]] = []
    for r in resolution.get("results", []):
        order = order_from_dict(r["order"])
        results.append({**r, "power": order.power, "order_str": r.get("order_str") or format_order(order)})
    for r in results:
        reason = result_reason(r, results)
        if reason is not None:
            r["reason"] = reason
        r.update(bounce_rivals(r, results))
    return results


def _snapshot_board(state: GameState) -> dict[str, Any]:
    """The view-shaped ``units`` and ``supply_centers`` a ``map_snapshots`` row keeps."""
    board = board_view(state)
    return {"units": board["units"], "supply_centers": board["supply_centers"]}


def _centre_changes(before: Any, after: Any) -> dict[str, dict[str, Any]]:
    """Per power whose centres changed between two ``ownership`` maps:
    ``{"FRANCE": {"gained": ["BEL"], "lost": [], "count": 6}}`` (BW1)."""
    out: dict[str, dict[str, Any]] = {}
    for power in sorted(set(before.values()) | set(after.values())):
        gained = sorted(p for p, o in after.items() if o == power and before.get(p) != power)
        lost = sorted(p for p, o in before.items() if o == power and after.get(p) != power)
        if gained or lost:
            out[power] = {"gained": gained, "lost": lost, "count": sum(1 for o in after.values() if o == power)}
    return out


def _dislodger(results: list[dict[str, Any]], province: str) -> str:
    """" by A TYR (ITALY)": the successful move into ``province`` that dislodged
    the unit there, or "" if the stored results do not name one."""
    for r in results:
        if r["order"]["type"] == "MOVE" and r["result"] == "OK" and r["order"]["dest"].split("/")[0] == province:
            return f" by {_order_str(r).partition(' - ')[0]} ({r['order']['power']})"
    return ""


def _province(loc: Any) -> str:
    return str(loc or "").split("/")[0]


def bounce_rivals(r: dict[str, Any], results: list[dict[str, Any]]) -> dict[str, Any]:
    """Who a bounced move ran into (CR1), read from the turn's other results:

    - ``bounced_off``: ``"RUSSIA's A GAL"``, the unit that kept the destination
      (it held, or its own move out failed, or it swapped places with the mover);
    - ``occupant_move_to``: ``"MUN"``, only with ``bounced_off``, when that unit was
      itself ordered to move elsewhere and failed (it was still there; a swap
      attempt is not this);
    - ``bounced_with``: the other units that moved to the same province, as
      ``["RUSSIA's A WAR"]`` -- those that failed too (a true standoff);
    - ``beaten_by``: ``"TURKEY's A BUL"``, a rival mover whose move *succeeded*: the
      unit lost to a stronger move into the province, it did not stand off.

    Empty when ``r`` is not a bounced move or no rival is found (the stored
    results of an older turn may be incomplete). A unit's power is the order's."""
    order = r["order"]
    if order["type"] != "MOVE" or r["result"] != "BOUNCE":
        return {}
    dest = _province(order["dest"])
    origin = _province(order["unit"])
    out: dict[str, Any] = {}
    movers: list[str] = []
    for o in results:
        if o is r:
            continue
        oo = o["order"]
        if oo["type"] in ("BUILD", "DISBAND", "WAIVE", "RETREAT"):
            continue
        unit = f"{oo['power']}'s {_unit_text(o)}"
        here = _province(oo.get("unit"))
        if here == dest:
            # A holder that was dislodged this turn is not what the mover bounced
            # off (the move that dislodged it is listed below); one whose support
            # was merely cut, or whose move failed, still stands there.
            if not (o.get("dislodged") or (oo["type"] == "MOVE" and o["result"] == "OK")):
                out["bounced_off"] = unit
                # An occupant whose own move failed (not a head-to-head swap) kept the
                # province only because it never left: say where it was going.
                if oo["type"] == "MOVE" and _province(oo["dest"]) != origin:
                    out["occupant_move_to"] = _province(oo["dest"])
                else:
                    out.pop("occupant_move_to", None)
        elif oo["type"] == "MOVE" and _province(oo["dest"]) == dest and here != origin:
            if o["result"] == "OK":
                out["beaten_by"] = unit
            else:
                movers.append(unit)
    if movers:
        out["bounced_with"] = movers
    return out


def _bounce_phrase(rivals: dict[str, Any]) -> str:
    """" off RUSSIA's A GAL" / " (RUSSIA's A WAR also moved there)" for a ``bounce_rivals`` result."""
    if "occupant_move_to" in rivals and "bounced_off" in rivals:
        return f" (the province was still occupied by {rivals['bounced_off']}, whose move to {rivals['occupant_move_to']} failed)"
    if "bounced_off" in rivals:
        return f" off {rivals['bounced_off']}"
    if "beaten_by" in rivals:
        return f" ({rivals['beaten_by']} moved in with more support)"
    movers = rivals.get("bounced_with")
    if not movers:
        return ""
    names = movers[0] if len(movers) == 1 else f"{', '.join(movers[:-1])} and {movers[-1]}"
    return f" ({names} also moved there)"


def _unit_text(r: dict[str, Any]) -> str:
    """"A BUR": the unit a stored result's order is for."""
    return " ".join(_order_str(r).split()[:2])


def result_reason(r: dict[str, Any], results: list[dict[str, Any]]) -> Optional[str]:
    """Why an order failed, when the bare code would mislead (CA4), read from the
    other results of the same resolution:

    - a ``VOID`` support of a move onto a unit of the supporter's own power that
      stayed: "it would dislodge your own A BUR" (DATC 6.D.10; the order was legal);
    - a ``NO_CONVOY`` move or convoy whose convoying fleet was dislodged:
      "F NTH was dislodged";
    - a ``VOID`` support or convoy that was legal but found no matching order:
      "A VEN did not move to TRI", "A LON held", "A HOL moved by land, so the
      convoy was not used".

    ``None`` when the code says it all."""
    order, code = r["order"], r["result"]
    if order["type"] == "SUPPORT_MOVE" and code == "VOID":
        origin, dest = _province(order.get("origin")), _province(order.get("dest"))
        if not any(
            o["order"]["type"] == "MOVE"
            and _province(o["order"].get("unit")) == origin
            and _province(o["order"].get("dest")) == dest
            for o in results
        ):
            return _unordered_support_reason(r, results)  # void for want of the supported move
        for o in results:
            moved_out = o["order"]["type"] == "MOVE" and o["result"] == "OK"
            if _province(o["order"].get("unit")) == dest and o["order"]["power"] == order["power"] and not moved_out:
                return f"it would dislodge your own {_unit_text(o)}"
        return None
    if order["type"] == "SUPPORT_HOLD" and code == "VOID":
        return _unordered_support_reason(r, results)
    if order["type"] == "CONVOY" and code == "VOID":
        return _unused_convoy_reason(r, results)
    if code == "NO_CONVOY" and order["type"] in ("MOVE", "CONVOY"):
        origin = _province(order.get("unit") if order["type"] == "MOVE" else order.get("origin"))
        dest = _province(order.get("dest"))
        lost = sorted(
            _unit_text(o)
            for o in results
            if o is not r
            and o["order"]["type"] == "CONVOY"
            # DISLODGED, not just the flag: a fleet off any route has a VOID
            # convoy that can be dislodged too, and broke nothing.
            and o["result"] == "DISLODGED"
            and _province(o["order"].get("origin")) == origin
            and _province(o["order"].get("dest")) == dest
        )
        if lost:
            names = lost[0] if len(lost) == 1 else f"{', '.join(lost[:-1])} and {lost[-1]}"
            return f"{names} {'was' if len(lost) == 1 else 'were'} dislodged"
    return None


def _supporter_reaches(r: dict[str, Any], target: str) -> bool:
    """Whether the supporting unit borders ``target``: a support it cannot reach is
    genuinely invalid, not merely unmatched by an order."""
    game_map = load_standard_map()
    here = location_from_str(r["order"]["unit"])
    if _unit_text(r).startswith("A"):
        return target in game_map.army_moves(here.province)
    return any(dest.province == target for dest in game_map.fleet_moves(here))


def _unordered_support_reason(r: dict[str, Any], results: list[dict[str, Any]]) -> Optional[str]:
    """Why a legal support that found nothing to support was void: the supported unit
    did not make that move (``A SPA did not move to MAR``), or a hold-supported unit
    moved (``A SPA moved``). ``None`` when the order was genuinely invalid (no such
    supporter, out of its reach, or no unit to support) so the caller keeps "invalid"."""
    order = r["order"]
    if order["type"] == "SUPPORT_MOVE":
        origin, dest = _province(order.get("origin")), _province(order.get("dest"))
        if not _supporter_reaches(r, dest):
            return None
        for o in results:
            if _province(o["order"].get("unit")) == origin:
                return f"{_unit_text(o)} did not move to {dest}"
        return None
    target = _province(order.get("target"))
    if not _supporter_reaches(r, target):
        return None
    for o in results:
        if _province(o["order"].get("unit")) == target and o["order"]["type"] == "MOVE":
            return f"{_unit_text(o)} moved" if o["result"] == "OK" else f"{_unit_text(o)} was ordered to move"
    return None


def _convoy_route_through(r: dict[str, Any], results: list[dict[str, Any]], origin: str, dest: str) -> bool:
    """Whether the convoying fleet lies on a possible route from ``origin`` to
    ``dest`` on the turn's board (every unit has a result; only sea fleets make a
    route): a convoy off any route is genuinely invalid."""
    fleets = frozenset(
        Unit(UnitKind.FLEET, o["order"]["power"], location_from_str(o["order"]["unit"]))
        for o in results
        if _unit_text(o).startswith("F")
    )
    board = GameState(1901, Season.SPRING, PhaseType.MOVEMENT, units=fleets)
    fleet = _province(r["order"].get("unit"))
    return convoy_route_possible(load_standard_map(), board, origin, dest, through=fleet)


def _unused_convoy_reason(r: dict[str, Any], results: list[dict[str, Any]]) -> Optional[str]:
    """Why a legal convoy carried nothing: the army walked there instead (a foreign
    convoy without VIA, adjudication.md §6), moved elsewhere, held, or did
    something else. ``None`` when the order was genuinely invalid (no army there,
    or the fleet on no possible route), so the caller keeps "invalid"."""
    order = r["order"]
    origin, dest = _province(order.get("origin")), _province(order.get("dest"))
    army = next((o for o in results if _province(o["order"].get("unit")) == origin), None)
    if army is None or not _unit_text(army).startswith("A") or army["result"] == "VOID":
        return None
    if not _convoy_route_through(r, results, origin, dest):
        return None
    unit, kind, moved = _unit_text(army), army["order"]["type"], army["result"] == "OK"
    if kind == "MOVE" and _province(army["order"].get("dest")) == dest:
        how = "moved" if moved else "tried to move"
        return f"{unit} {how} to {dest} by land, so the convoy was not used"
    if kind == "MOVE":
        there = _province(army["order"].get("dest"))
        return f"{unit} moved to {there} instead" if moved else f"{unit} tried to move to {there} instead"
    if kind == "HOLD":
        return f"{unit} held"
    return f"{unit} did not move to {dest}"


def _ordered_province(order: str) -> str:
    """The province an order string is about: the ordered unit's, or the build or
    disband site's ("A PAR - BUR" -> "PAR", "BUILD F STP/SC" -> "STP", "WAIVE" -> "")."""
    words = order.split()
    if not words or words[0].upper() == "WAIVE":
        return ""
    index = 2 if words[0].upper() in ("D", "DISBAND", "BUILD", "B") else 1
    return words[index].split("/")[0].upper() if len(words) > index else ""


def _outcome_line(r: dict[str, Any], results: list[dict[str, Any]]) -> Optional[str]:
    """One unit's line in the turn DM's results (BW1), or ``None`` for a result
    another notice already tells (a bounced or unordered retreat disband,
    civil disorder, a trapped unit) or a waive."""
    kind, code, text = r["order"]["type"], r["result"], _order_str(r)
    unordered = bool(r.get("unordered"))
    province = str(r["order"].get("unit", "")).split("/")[0]
    if kind == "HOLD":
        unit = text.removesuffix(" H")
        no_order = " (no order)" if unordered else ""
        if r.get("dislodged"):
            return f"{unit}{no_order} was dislodged{_dislodger(results, province)}."
        return f"{unit} held{no_order}."
    if kind == "RETREAT":
        unit, _, dest = text.partition(" R ")
        if code == "OK":
            return f"{unit} retreated to {dest}."
        return None if code == "BOUNCE" else f"{text} was invalid, so {unit} was disbanded."
    if kind in ("BUILD", "DISBAND") and code == "VOID":
        return f"{text} was invalid, so nothing happened."
    if kind == "DISBAND":
        return None if unordered or r.get("civil_disorder") else f"{text.removeprefix('D ')} was disbanded."
    if kind == "BUILD":
        return f"{text.removeprefix('BUILD ')} was built."
    if kind == "WAIVE":
        return None
    if text.endswith(" VIA"):  # the engine's canonical convoyed move; players are taught "VIA CONVOY"
        text += " CONVOY"
    gloss = {
        "OK": "succeeded",
        "BOUNCE": "bounced",
        "CUT": "was cut",
        "VOID": "was invalid, so the unit held",
        "NO_CONVOY": "failed: no convoy route",
        "DISLODGED": "failed",
    }.get(code, code.lower())
    reason = result_reason(r, results)
    if reason is not None:
        gloss = f"had no effect: {reason}" if code == "VOID" else f"failed: the convoy was broken when {reason}"
    if code == "BOUNCE":
        gloss += _bounce_phrase(bounce_rivals(r, results))
    if r.get("dislodged"):
        return f"{text} {gloss}; dislodged{_dislodger(results, province)}."
    return f"{text} {gloss}."


def _resolution_dict(resolution: Any, board: GameState) -> dict[str, Any]:
    """``resolution_to_dict``, each result carrying a truthful ``order_str``
    formatted against ``board``, the pre-adjudication state."""
    kind_by_province = kind_by_province_of(board)
    resolution_dict = resolution_to_dict(resolution)
    resolution_dict["phase"] = board.phase_name
    # The board the orders were given on: units, then dislodged units (a retreat
    # phase's orders name those). Who owned and what kind each ordered or
    # supported unit is cannot be recovered once units have moved (DAIDE's ORD).
    resolution_dict["units"] = [unit_to_dict(u) for u in board.units] + [
        unit_to_dict(du.unit) for du in board.dislodged
    ]
    resolution_dict["results"] = [
        {**r, "order_str": format_order(order_from_dict(r["order"]), kind_by_province)}
        for r in resolution_dict["results"]
    ]
    return resolution_dict


def board_view(state: GameState) -> dict[str, Any]:
    """The board half of ``GameService.view``: phase, units, centres, dislodged
    units and standoffs of ``state``, with nothing about seats or pending orders."""
    units = sorted(state.units, key=lambda x: str(x.location))
    units_by_power: dict[str, list[dict[str, Any]]] = {}
    for u in units:
        units_by_power.setdefault(u.power, []).append(unit_to_dict(u))
    return {
        "phase": state.phase_name,
        "year": state.year,
        "season": state.season.value,
        "phase_type": state.phase_type.value,
        "status": state.status.value,
        "winners": sorted(state.winners) if state.winners is not None else None,
        "units": [unit_to_dict(u) for u in units],
        "units_by_power": units_by_power,
        "ownership": dict(state.ownership),
        "supply_centers": dict(state.ownership),
        "dislodged": [_dislodged_view(du) for du in state.dislodged],
        "contested": sorted(state.contested),
    }


def _dislodged_view(du: Any) -> dict[str, Any]:
    return {
        "unit": unit_to_dict(du.unit),
        "attacker_origin": du.attacker_origin,
        "retreats": [str(loc) for loc in du.retreats],
    }


def _with_typed_kind(order: Order, raw: str, kinds: dict[str, str]) -> dict[str, str]:
    """``kinds`` plus, for the unit a support or convoy names, the kind the player
    typed -- when no unit stands there to say. An order does not carry that kind,
    so ``A BER S F KIE`` with the fleet gone from KIE was echoed ``A BER S A KIE``.
    The board's own unit, when there is one, still decides."""
    target = order.target if isinstance(order, SupportHold) else getattr(order, "origin", None)
    if target is None or target.province in kinds:
        return kinds
    tokens = raw.upper().split()
    if len(tokens) > 3 and tokens[2] in ("S", "C") and tokens[3] in ("A", "F"):
        return {**kinds, target.province: tokens[3]}
    return kinds


def kind_by_province_of(state: GameState) -> dict[str, str]:
    """province -> "A"/"F" for every unit on the board, standing or dislodged.

    Feeds ``format_order``'s ``kind_by_province`` so displayed unit letters are
    truthful instead of inferred from coast presence (see ``format_order``'s
    docstring). Dislodged units are included too -- during a retreat phase the
    unit a ``Retreat`` order names has already been removed from ``state.units``
    and lives only in ``state.dislodged``, so leaving it out would silently
    reintroduce the same mislabeling for retreat orders.
    """
    out = {u.province: u.kind.value for u in state.units}
    for du in state.dislodged:
        out[du.unit.province] = du.unit.kind.value
    return out
