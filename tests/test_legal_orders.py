"""Tests for ``server.legal_orders`` — phase-aware legal order enumeration.

Pure engine + module tests: no DB, no FastAPI app, no fixtures beyond the
bundled standard map. Builds ``GameState``s directly (movement, retreat,
build, disband) the same way ``tests/datc`` does, using the ``Harness``
helper for the retreat case so the dislodgement and its precomputed
``DislodgedUnit.retreats`` come from a real ``adjudicate_movement`` run
rather than being hand-rolled.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from engine.game import Game
from engine.map_loader import load_standard_map
from engine.orders.parser import parse_order
from engine.orders.validation import validate
from engine.types import (
    DislodgedUnit,
    GameState,
    GameStatus,
    Location,
    PhaseType,
    ProvinceType,
    ResultCode,
    Season,
    Unit,
    UnitKind,
)
from server.game_service import GameService
from server.legal_orders import legal_orders_for_power, powers_with_orders_to_give
from tests.datc.harness import Harness

pytestmark = pytest.mark.unit

_MAP = load_standard_map()


def _assert_all_orders_valid(map_, state: GameState, power: str) -> dict:
    data = legal_orders_for_power(map_, state, power)
    for s in data["orders"]:
        order = parse_order(s, power=power, map=map_)
        vr = validate(order, state, map_)
        assert vr.ok, f"{power}: emitted order {s!r} failed validate(): {vr.reason}"
    for key, bucket in data["orders_by_unit"].items():
        for s in bucket:
            order = parse_order(s, power=power, map=map_)
            vr = validate(order, state, map_)
            assert vr.ok, f"{power}: {key} order {s!r} failed validate(): {vr.reason}"
    return data


def _initial_movement_state() -> GameState:
    return GameState(
        year=_MAP.start_year,
        season=_MAP.start_season,
        phase_type=PhaseType.MOVEMENT,
        units=_MAP.starting_units,
        ownership=dict(_MAP.initial_ownership),
    )


def _retreat_state() -> GameState:
    """A retreat-phase state: France's army at Picardy dislodged by Germany.

    ``adjudicate_movement`` alone leaves ``phase_type`` at MOVEMENT — the
    MOVEMENT -> RETREAT transition happens one level up, in
    ``Game._transition`` (``engine/game.py``: ``replace(post,
    phase_type=PhaseType.RETREAT)`` when ``post.dislodged`` is non-empty).
    Reproduce that same transition here so the state handed to
    ``legal_orders_for_power`` looks exactly like a real retreat phase.
    """
    h = Harness()
    h.units("FRANCE", "A PIC")
    h.units("GERMANY", "A BEL", "A BUR")
    h.orders("FRANCE", "A PIC H")
    h.orders("GERMANY", "A BEL S A BUR - PIC", "A BUR - PIC")
    h.adjudicate()
    assert h.dislodged_provinces() == {"PIC"}
    assert h.new_state is not None
    return replace(h.new_state, phase_type=PhaseType.RETREAT)


def _build_state() -> GameState:
    """France: 3 home centers owned, 1 unit on board -> delta = +2."""
    return GameState(
        year=1901,
        season=Season.WINTER,
        phase_type=PhaseType.ADJUSTMENT,
        units=frozenset({Unit(UnitKind.ARMY, "FRANCE", Location("PAR"))}),
        ownership=dict(_MAP.initial_ownership),
    )


def _disband_state() -> GameState:
    """France: 3 home centers owned, 4 units on board -> delta = -1."""
    return GameState(
        year=1901,
        season=Season.WINTER,
        phase_type=PhaseType.ADJUSTMENT,
        units=frozenset(
            {
                Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
                Unit(UnitKind.ARMY, "FRANCE", Location("MAR")),
                Unit(UnitKind.FLEET, "FRANCE", Location("BRE")),
                Unit(UnitKind.ARMY, "FRANCE", Location("BUR")),
            }
        ),
        ownership=dict(_MAP.initial_ownership),
    )


def _balanced_state() -> GameState:
    """France: 3 home centers owned, 3 units on board -> delta = 0."""
    return GameState(
        year=1901,
        season=Season.WINTER,
        phase_type=PhaseType.ADJUSTMENT,
        units=frozenset(
            {
                Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
                Unit(UnitKind.ARMY, "FRANCE", Location("MAR")),
                Unit(UnitKind.FLEET, "FRANCE", Location("BRE")),
            }
        ),
        ownership=dict(_MAP.initial_ownership),
    )


# ---------------------------------------------------------------------------
# 1. The property test that carries this PR.
# ---------------------------------------------------------------------------


class TestEmittedOrdersAlwaysValidate:
    def test_movement_state_all_powers(self) -> None:
        state = _initial_movement_state()
        for power in sorted({u.power for u in state.units}):
            _assert_all_orders_valid(_MAP, state, power)

    def test_retreat_state_all_powers(self) -> None:
        state = _retreat_state()
        for power in sorted({u.power for u in state.units} | {du.power for du in state.dislodged}):
            _assert_all_orders_valid(_MAP, state, power)

    def test_build_state(self) -> None:
        _assert_all_orders_valid(_MAP, _build_state(), "FRANCE")

    def test_disband_state(self) -> None:
        _assert_all_orders_valid(_MAP, _disband_state(), "FRANCE")


# ---------------------------------------------------------------------------
# 2. Retreat phase: only R/D forms, destinations match DislodgedUnit.retreats.
# ---------------------------------------------------------------------------


class TestRetreatPhase:
    def test_only_retreat_and_disband_forms(self) -> None:
        state = _retreat_state()
        data = legal_orders_for_power(_MAP, state, "FRANCE")
        for s in data["orders"]:
            verb_ok = " R " in s or s.startswith("D ")
            assert verb_ok, f"unexpected non-retreat/disband order in retreat phase: {s!r}"

    def test_destinations_match_precomputed_retreats(self) -> None:
        state = _retreat_state()
        du = state.dislodged_at("PIC")
        assert du is not None
        data = legal_orders_for_power(_MAP, state, "FRANCE")
        emitted_dests = {
            s.split(" R ")[1] for s in data["orders"] if " R " in s
        }
        expected_dests = {str(loc) for loc in du.retreats}
        assert emitted_dests == expected_dests

    def test_disband_offered_for_dislodged_unit(self) -> None:
        state = _retreat_state()
        data = legal_orders_for_power(_MAP, state, "FRANCE")
        assert "D A PIC" in data["orders"]

    def test_units_field_reflects_dislodged_unit(self) -> None:
        state = _retreat_state()
        data = legal_orders_for_power(_MAP, state, "FRANCE")
        assert data["units"] == [
            {"kind": "A", "location": "PIC", "province": "PIC", "coast": None, "attacker_origin": "BUR"}
        ]


# ---------------------------------------------------------------------------
# 3. Adjustment phase: builds/waive vs disbands vs nothing.
# ---------------------------------------------------------------------------


class TestAdjustmentPhase:
    def test_delta_positive_offers_builds_and_waive_no_disband(self) -> None:
        data = legal_orders_for_power(_MAP, _build_state(), "FRANCE")
        assert data["adjustment"] == {"delta": 2, "action": "build", "slots": 2, "centers": 3, "units": 1}
        assert "WAIVE" in data["orders"]
        assert any(o.startswith("BUILD ") for o in data["orders"])
        assert not any(o.startswith("D ") for o in data["orders"])

    def test_delta_negative_offers_only_disbands(self) -> None:
        data = legal_orders_for_power(_MAP, _disband_state(), "FRANCE")
        assert data["adjustment"] == {"delta": -1, "action": "disband", "slots": 1, "centers": 3, "units": 4}
        assert data["orders"], "expected disband candidates"
        assert all(o.startswith("D ") for o in data["orders"])
        assert "WAIVE" not in data["orders"]
        assert not any(o.startswith("BUILD ") for o in data["orders"])
        # one D candidate per unit actually on the board
        assert set(data["orders"]) == {
            "D A PAR",
            "D A MAR",
            "D F BRE",
            "D A BUR",
        }

    def test_delta_zero_offers_nothing(self) -> None:
        data = legal_orders_for_power(_MAP, _balanced_state(), "FRANCE")
        assert data["adjustment"] == {"delta": 0, "action": "none", "slots": 0, "centers": 3, "units": 3}
        assert data["orders"] == []
        assert data["orders_by_unit"] == {}

    def test_split_coast_home_center_offers_both_coasts(self) -> None:
        """Russia with no units on board: St. Petersburg is a split-coast home
        center, so builds should offer an army and a fleet on each coast."""
        state = GameState(
            year=1901,
            season=Season.WINTER,
            phase_type=PhaseType.ADJUSTMENT,
            units=frozenset(),
            ownership=dict(_MAP.initial_ownership),
        )
        data = _assert_all_orders_valid(_MAP, state, "RUSSIA")
        assert data["adjustment"]["action"] == "build"
        assert "BUILD A STP" in data["orders"]
        assert "BUILD F STP/NC" in data["orders"]
        assert "BUILD F STP/SC" in data["orders"]
        assert "F STP/NC" in data["orders_by_unit"]
        assert "F STP/SC" in data["orders_by_unit"]
        assert "A STP" in data["orders_by_unit"]


# ---------------------------------------------------------------------------
# 4. Coast regression: STP/SC must not leak STP/NC-only destinations.
# ---------------------------------------------------------------------------


class TestCoastRegression:
    def test_fleet_at_split_coast_uses_its_own_coast_adjacency(self) -> None:
        unit = Unit(UnitKind.FLEET, "RUSSIA", Location("STP", "SC"))
        state = GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=frozenset({unit}),
            ownership=dict(_MAP.initial_ownership),
        )
        data = legal_orders_for_power(_MAP, state, "RUSSIA")
        moves = {o for o in data["orders"] if o.startswith("F STP/SC - ")}
        move_dests = {o.split(" - ")[1] for o in moves}
        expected = {str(loc) for loc in _MAP.fleet_moves(Location("STP", "SC"))}
        assert move_dests == expected
        # STP/NC-only destinations must not appear via this coast.
        nc_only = {
            str(loc)
            for loc in _MAP.fleet_moves(Location("STP", "NC"))
        } - expected
        assert nc_only, "test fixture assumption: NC and SC should differ"
        assert not (move_dests & nc_only)


class TestSplitCoastSupport:
    """A support into BUL/SPA/STP names the province, never a coast: the bare
    form counts whichever coast the mover takes, a coasted one naming the
    wrong coast is void (DATC 6.B.9), so offering only coasted supports made
    the player guess the ally's coast."""

    def _state(self) -> GameState:
        units = frozenset(
            {
                Unit(UnitKind.FLEET, "FRANCE", Location("POR")),
                Unit(UnitKind.FLEET, "FRANCE", Location("MAO")),
                Unit(UnitKind.ARMY, "FRANCE", Location("GAS")),
                Unit(UnitKind.FLEET, "ITALY", Location("WES")),
            }
        )
        return GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=units,
            ownership=dict(_MAP.initial_ownership),
        )

    def test_support_into_split_coast_is_offered_once_without_coast(self) -> None:
        data = _assert_all_orders_valid(_MAP, self._state(), "FRANCE")
        por = data["orders_by_unit"]["F POR"]
        # The fleet's move offers both coasts; the support only the province, once.
        assert "F MAO - SPA/NC" in data["orders_by_unit"]["F MAO"]
        assert "F MAO - SPA/SC" in data["orders_by_unit"]["F MAO"]
        assert por.count("F POR S F MAO - SPA") == 1
        assert [o for o in por if " S " in o and "SPA/" in o] == []
        # An army's support into Spain stays the one bare order too.
        assert por.count("F POR S A GAS - SPA") == 1
        # Every bucket is free of duplicates.
        for key, bucket in data["orders_by_unit"].items():
            assert len(bucket) == len(set(bucket)), key

    def test_offered_bare_support_counts_for_either_coast(self) -> None:
        for coast in ("NC", "SC"):
            h = Harness()
            h.units("FRANCE", "F POR", "F MAO")
            h.units("ITALY", "F WES")
            h.orders("FRANCE", "F POR S F MAO - SPA", f"F MAO - SPA/{coast}")
            h.orders("ITALY", "F WES - SPA/SC")
            h.adjudicate()
            h.assert_success("F POR")
            h.assert_success("F MAO")
            h.assert_bounce("F WES")
            assert h.unit_powers_at("SPA") == "FRANCE"


# ---------------------------------------------------------------------------
# 5. orders_by_unit key invariant.
# ---------------------------------------------------------------------------


class TestOrdersByUnitKeyInvariant:
    def _check(self, data: dict) -> None:
        """Every key is ``f"{kind} {location}"`` and every string in its bucket
        names that unit.

        For Hold/Move/Support/Convoy/Retreat orders the canonical grammar puts
        the unit first, so the string starts with the key (as the brief
        states). ``Disband``/``Build`` are verb-first in the engine's own
        grammar (``format_order`` renders ``"D A PAR"`` / ``"BUILD F BRE"``) —
        for those the key can only match as a suffix, not a prefix. Accepting
        either keeps the invariant meaningful (the key's exact text names the
        unit the order acts on) without asserting something the canonical
        grammar cannot satisfy.
        """
        for key, bucket in data["orders_by_unit"].items():
            parts = key.split(" ")
            assert len(parts) == 2, f"malformed key: {key!r}"
            assert parts[0] in ("A", "F"), f"malformed key kind: {key!r}"
            for s in bucket:
                assert s.startswith(key) or s.endswith(key), (
                    f"order {s!r} does not name its key {key!r}"
                )

    def test_movement(self) -> None:
        state = _initial_movement_state()
        data = legal_orders_for_power(_MAP, state, "FRANCE")
        self._check(data)
        # Fleet key carries its coast.
        stp_state = GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=frozenset({Unit(UnitKind.FLEET, "RUSSIA", Location("STP", "SC"))}),
            ownership=dict(_MAP.initial_ownership),
        )
        stp_data = legal_orders_for_power(_MAP, stp_state, "RUSSIA")
        self._check(stp_data)
        assert "F STP/SC" in stp_data["orders_by_unit"]
        assert "F STP" not in stp_data["orders_by_unit"]

    def test_retreat(self) -> None:
        state = _retreat_state()
        data = legal_orders_for_power(_MAP, state, "FRANCE")
        self._check(data)

    def test_build_and_disband(self) -> None:
        self._check(legal_orders_for_power(_MAP, _build_state(), "FRANCE"))
        self._check(legal_orders_for_power(_MAP, _disband_state(), "FRANCE"))


# ---------------------------------------------------------------------------
# 6. format_order fleet-letter trap: fleets at non-split provinces emit "F".
# ---------------------------------------------------------------------------


class TestFleetLetterTrap:
    @pytest.mark.parametrize("province", ["BRE", "LON"])
    def test_fleet_at_non_split_province_emits_f(self, province: str) -> None:
        unit = Unit(UnitKind.FLEET, "FRANCE", Location(province))
        state = GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=frozenset({unit}),
            ownership=dict(_MAP.initial_ownership),
        )
        data = legal_orders_for_power(_MAP, state, unit.power)
        assert data["orders"], f"expected some orders for a fleet at {province}"
        for s in data["orders"]:
            assert s.startswith(f"F {province}"), (
                f"fleet at {province} emitted a non-'F'-prefixed order: {s!r}"
            )
        assert not any(s.startswith(f"A {province}") for s in data["orders"])


# ---------------------------------------------------------------------------
# 7. Who actually has to act this phase (feeds ``GameService.orders_status``).
# ---------------------------------------------------------------------------


class TestPowersWithOrdersToGive:
    def test_movement_every_power_with_a_unit(self) -> None:
        state = _initial_movement_state()
        assert powers_with_orders_to_give(_MAP, state) == frozenset(
            {"AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"}
        )

    def test_movement_eliminated_power_excluded(self) -> None:
        state = _initial_movement_state()
        state = replace(state, units=frozenset(u for u in state.units if u.power != "ITALY"))
        assert "ITALY" not in powers_with_orders_to_give(_MAP, state)

    def test_retreat_only_the_dislodged_power(self) -> None:
        state = _retreat_state()
        # Germany has units on the board but nothing to retreat.
        assert powers_with_orders_to_give(_MAP, state) == frozenset({"FRANCE"})

    def test_retreat_a_power_whose_units_can_only_disband_is_excluded(self) -> None:
        """BJ2: a trapped unit is disbanded whatever its power orders."""
        state = _retreat_state()
        (du,) = state.dislodged
        trapped = replace(state, dislodged=frozenset({replace(du, retreats=())}))
        assert powers_with_orders_to_give(_MAP, trapped) == frozenset()
        # One unit with somewhere to go is enough to owe orders.
        both = replace(state, dislodged=frozenset({du, DislodgedUnit(
            unit=Unit(UnitKind.ARMY, "FRANCE", Location("BEL")),
            attacker_origin="RUH", retreats=())}))
        assert powers_with_orders_to_give(_MAP, both) == frozenset({"FRANCE"})

    def test_adjustment_build_and_disband_only(self) -> None:
        build = _build_state()  # France delta +2, everyone else owns SCs, no units
        # The other six powers own their home centres and field no units, so
        # they are all owed builds too and all have vacant home centres.
        assert powers_with_orders_to_give(_MAP, build) == frozenset(
            {"AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"}
        )
        disband = _disband_state()
        assert "FRANCE" in powers_with_orders_to_give(_MAP, disband)

    def test_adjustment_balanced_power_excluded(self) -> None:
        balanced = _balanced_state()
        assert "FRANCE" not in powers_with_orders_to_give(_MAP, balanced)

    def test_adjustment_build_owed_but_no_vacant_home_centre_excluded(self) -> None:
        # France owns 4 centres (BEL captured) but all three home centres are
        # occupied: delta +1, zero legal builds -> nothing to order. The menu
        # offers no WAIVE either (the adjudicator waives for it), so the clients
        # say "nothing to order" rather than a lone WAIVE the power need not send.
        ownership = dict(_MAP.initial_ownership)
        ownership["BEL"] = "FRANCE"
        state = GameState(
            year=1901,
            season=Season.WINTER,
            phase_type=PhaseType.ADJUSTMENT,
            units=frozenset(
                {
                    Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
                    Unit(UnitKind.ARMY, "FRANCE", Location("MAR")),
                    Unit(UnitKind.FLEET, "FRANCE", Location("BRE")),
                }
            ),
            ownership=ownership,
        )
        menu = legal_orders_for_power(_MAP, state, "FRANCE")
        assert menu["orders"] == []
        assert menu["orders_by_unit"] == {}
        assert menu["adjustment"] == {"delta": 1, "action": "build", "slots": 0, "centers": 4, "units": 3}
        assert "FRANCE" not in powers_with_orders_to_give(_MAP, state)

    def test_agrees_with_legal_orders_menu(self) -> None:
        """Listed exactly when ``legal_orders_for_power`` offers a real choice."""
        for state in (_initial_movement_state(), _retreat_state(), _build_state(),
                      _disband_state(), _balanced_state()):
            expected = set()
            candidates = (
                {u.power for u in state.units}
                | {du.power for du in state.dislodged}
                | set(state.ownership.values())
            )
            for power in candidates:
                menu = [o for o in legal_orders_for_power(_MAP, state, power)["orders"]
                        if o != "WAIVE"]
                if menu:
                    expected.add(power)
            assert powers_with_orders_to_give(_MAP, state) == frozenset(expected), state.phase_name


class TestConvoyChains:
    """The menus never offered an army a move by convoy, and offered a fleet only
    convoys between two provinces it touched itself -- so from the web client
    (menus only) and the bot's buttons no army could be convoyed at all."""

    def _state(self) -> GameState:
        return GameState(
            year=1901, season=Season.SPRING, phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "ENGLAND", Location("LON")),
                Unit(UnitKind.FLEET, "ENGLAND", Location("ENG")),
                Unit(UnitKind.FLEET, "FRANCE", Location("MAO")),  # a foreign fleet extends the chain
            }),
            ownership={},
        )

    def test_an_army_is_offered_every_shore_of_the_chain(self) -> None:
        data = _assert_all_orders_valid(_MAP, self._state(), "ENGLAND")
        via = [o for o in data["orders_by_unit"]["A LON"] if o.endswith(" VIA")]
        # ENG + MAO touch these. WAL is next to LON, so it is offered both as an
        # ordinary move and by convoy.
        assert via == [
            "A LON - BEL VIA", "A LON - BRE VIA", "A LON - GAS VIA", "A LON - NAF VIA",
            "A LON - PIC VIA", "A LON - POR VIA", "A LON - SPA VIA", "A LON - WAL VIA",
        ]
        assert "A LON - WAL" in data["orders_by_unit"]["A LON"]

    def test_an_army_is_offered_a_convoy_into_a_neighbour(self) -> None:
        """``A X - Y VIA`` into an adjacent Y is the only way to ask for a
        (foreign) convoy there instead of walking (DATC 6.G.7); the menus
        offered only the land move, so the web and bot could not order it."""
        state = GameState(
            year=1901, season=Season.SPRING, phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "ENGLAND", Location("PIC")),
                Unit(UnitKind.FLEET, "FRANCE", Location("ENG")),
                Unit(UnitKind.ARMY, "FRANCE", Location("BEL")),
            }),
            ownership={},
        )
        bucket = _assert_all_orders_valid(_MAP, state, "ENGLAND")["orders_by_unit"]["A PIC"]
        assert "A PIC - BEL VIA" in bucket
        assert "A PIC - BRE VIA" in bucket
        assert "A PIC - BEL" in bucket
        # The foreign convoy carries it: the swap with A BEL succeeds (6.G.7's point).
        orders = [
            parse_order("A PIC - BEL VIA", power="ENGLAND", map=_MAP),
            parse_order("F ENG C A PIC - BEL", power="FRANCE", map=_MAP),
            parse_order("A BEL - PIC", power="FRANCE", map=_MAP),
        ]
        _, after = Game(map=_MAP, state=state).adjudicate(orders)
        assert Unit(UnitKind.ARMY, "ENGLAND", Location("BEL")) in after.state.units
        assert Unit(UnitKind.ARMY, "FRANCE", Location("PIC")) in after.state.units

    def test_no_convoy_into_a_neighbour_without_a_fleet(self) -> None:
        state = GameState(
            year=1901, season=Season.SPRING, phase_type=PhaseType.MOVEMENT,
            units=frozenset({Unit(UnitKind.ARMY, "ENGLAND", Location("PIC"))}),
            ownership={},
        )
        bucket = _assert_all_orders_valid(_MAP, state, "ENGLAND")["orders_by_unit"]["A PIC"]
        assert [o for o in bucket if o.endswith(" VIA")] == []

    def test_each_fleet_of_a_chain_can_carry_it_and_the_convoy_resolves(self) -> None:
        state = self._state()
        english = legal_orders_for_power(_MAP, state, "ENGLAND")["orders_by_unit"]["F ENG"]
        french = _assert_all_orders_valid(_MAP, state, "FRANCE")["orders_by_unit"]["F MAO"]
        assert "F ENG C A LON - SPA" in english
        assert "F MAO C A LON - SPA" in french  # MAO does not touch LON
        orders = [
            parse_order("A LON - SPA VIA", power="ENGLAND", map=_MAP),
            parse_order("F ENG C A LON - SPA", power="ENGLAND", map=_MAP),
            parse_order("F MAO C A LON - SPA", power="FRANCE", map=_MAP),
        ]
        _, after = Game(map=_MAP, state=state).adjudicate(orders)
        assert Unit(UnitKind.ARMY, "ENGLAND", Location("SPA")) in after.state.units

    def test_offered_convoys_are_exactly_those_the_adjudicator_does_not_void(self) -> None:
        """The menus (``_convoy_shores``) and the adjudicator's possible-route rule
        agree: for every sea fleet, army and coastal destination, the convoy is
        offered exactly when adjudicating it (with the army's ``VIA`` move) does
        not report it ``VOID``."""
        units = {
            Unit(UnitKind.ARMY, "ENGLAND", Location("LON")),
            Unit(UnitKind.FLEET, "ENGLAND", Location("ENG")),
            Unit(UnitKind.FLEET, "FRANCE", Location("MAO")),
            Unit(UnitKind.ARMY, "RUSSIA", Location("SWE")),
            Unit(UnitKind.FLEET, "RUSSIA", Location("BOT")),
            Unit(UnitKind.ARMY, "TURKEY", Location("GRE")),
            Unit(UnitKind.FLEET, "TURKEY", Location("AEG")),
            Unit(UnitKind.FLEET, "TURKEY", Location("CON")),
            Unit(UnitKind.FLEET, "TURKEY", Location("BLA")),
        }
        state = GameState(
            year=1901, season=Season.SPRING, phase_type=PhaseType.MOVEMENT,
            units=frozenset(units), ownership={},
        )
        coasts = sorted(p for p in _MAP.provinces if _MAP.province_type(p) is ProvinceType.COAST)
        armies = sorted((u for u in units if u.kind is UnitKind.ARMY), key=lambda u: u.province)
        fleets = sorted((u for u in units if u.kind is UnitKind.FLEET), key=lambda u: u.province)
        offered_count = 0
        for fleet in fleets:
            bucket = set(legal_orders_for_power(_MAP, state, fleet.power)["orders_by_unit"][f"F {fleet.province}"])
            for army in armies:
                for dest in coasts:
                    if dest == army.province:
                        continue
                    convoy = f"F {fleet.province} C A {army.province} - {dest}"
                    orders = [
                        parse_order(f"A {army.province} - {dest} VIA", power=army.power, map=_MAP),
                        parse_order(convoy, power=fleet.power, map=_MAP),
                    ]
                    resolution, _ = Game(map=_MAP, state=state).adjudicate(orders)
                    code = next(r.result for r in resolution.results if r.order == orders[1])
                    offered = convoy in bucket
                    offered_count += offered
                    assert offered == (code is not ResultCode.VOID), (convoy, code)
        assert offered_count > 0

    def test_a_convoyed_attack_can_be_supported(self) -> None:
        """Supports were offered only into the supported unit's land moves, so
        ``A HOL S A LON - BEL`` (the standard way to make a convoyed attack
        stick) could not be picked."""
        state = GameState(
            year=1901, season=Season.SPRING, phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "ENGLAND", Location("LON")),
                Unit(UnitKind.FLEET, "ENGLAND", Location("NTH")),
                Unit(UnitKind.ARMY, "ENGLAND", Location("HOL")),
            }),
            ownership={},
        )
        data = _assert_all_orders_valid(_MAP, state, "ENGLAND")
        assert "A HOL S A LON - BEL" in data["orders_by_unit"]["A HOL"]
        # Not a support into the supporter's own province.
        assert "A HOL S A LON - HOL" not in data["orders_by_unit"]["A HOL"]

    def test_a_support_needs_only_the_destination_in_reach(self) -> None:
        state = _initial_movement_state()
        state = GameState(
            year=state.year, season=state.season, phase_type=state.phase_type,
            units=frozenset({
                Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
                Unit(UnitKind.ARMY, "GERMANY", Location("BEL")),
            }),
            ownership={},
        )
        bucket = _assert_all_orders_valid(_MAP, state, "GERMANY")["orders_by_unit"]["A BEL"]
        assert "A BEL S A MUN - RUH" in bucket
        assert "A BEL S A MUN" not in bucket  # a support-hold does need MUN in reach


class TestOfferedConvoysAreReal:
    """A fleet in a sea was offered ``C A X - Y`` for every pair of coasts it
    touched, whatever stood there: ~40 entries for F NTH in F1901, including
    DEN's German fleet. Submitting ``F ION C A ALB - APU`` with an Austrian
    fleet in ALB then 500'd ``/games/set_orders`` and lost the whole batch."""

    def _adriatic(self) -> GameState:
        return GameState(
            year=1901, season=Season.FALL, phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.FLEET, "ITALY", Location("ION")),
                Unit(UnitKind.FLEET, "AUSTRIA", Location("ALB")),
                Unit(UnitKind.ARMY, "ITALY", Location("TUN")),
            }),
            ownership={},
        )

    def test_only_convoys_of_armies_on_the_board_are_offered(self) -> None:
        bucket = _assert_all_orders_valid(_MAP, self._adriatic(), "ITALY")["orders_by_unit"]["F ION"]
        convoys = [o for o in bucket if " C " in o]
        assert convoys == [
            "F ION C A TUN - ALB", "F ION C A TUN - APU", "F ION C A TUN - GRE", "F ION C A TUN - NAP",
        ]

    def test_a_fleet_with_no_army_on_its_shores_offers_no_convoy(self) -> None:
        state = GameState(
            year=1901, season=Season.FALL, phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.FLEET, "ENGLAND", Location("NTH")),
                Unit(UnitKind.FLEET, "GERMANY", Location("DEN")),
            }),
            ownership={},
        )
        bucket = _assert_all_orders_valid(_MAP, state, "ENGLAND")["orders_by_unit"]["F NTH"]
        assert [o for o in bucket if " C " in o] == []

    @pytest.mark.parametrize("power", ["ENGLAND", "FRANCE", "ITALY"])
    def test_every_offered_order_is_accepted_by_submission(self, power: str) -> None:
        """The menu and ``GameService`` must agree: every entry is accepted, and
        stored in a form that parses back (the 500 was in that re-parse)."""
        state = GameState(
            year=1901, season=Season.FALL, phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "ENGLAND", Location("LON")),
                Unit(UnitKind.FLEET, "ENGLAND", Location("ENG")),
                Unit(UnitKind.FLEET, "FRANCE", Location("MAO")),
                Unit(UnitKind.FLEET, "ITALY", Location("ION")),
                Unit(UnitKind.FLEET, "AUSTRIA", Location("ALB")),
            }),
            ownership={},
        )
        service = GameService(None, _MAP)
        offered = legal_orders_for_power(_MAP, state, power)["orders"]
        refused = []
        for order in offered:  # one at a time: the menu holds several per unit
            checks, parsed = service.sandbox_orders(state, {power: [order]})
            if not checks[power][0]["ok"] or len(parsed.get(power, [])) != 1:
                refused.append(checks[power][0])
        assert len(offered) > 10
        assert refused == []

    def test_a_multi_fleet_chain_is_still_offered(self) -> None:
        state = GameState(
            year=1901, season=Season.FALL, phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "ENGLAND", Location("LON")),
                Unit(UnitKind.FLEET, "ENGLAND", Location("ENG")),
                Unit(UnitKind.FLEET, "ENGLAND", Location("MAO")),
                Unit(UnitKind.FLEET, "ENGLAND", Location("WES")),
            }),
            ownership={},
        )
        data = _assert_all_orders_valid(_MAP, state, "ENGLAND")["orders_by_unit"]
        for fleet in ("F ENG", "F MAO", "F WES"):
            assert f"{fleet} C A LON - TUN" in data[fleet]
        assert "A LON - TUN VIA" in data["A LON"]


class TestFleetSupportOfItsOwnConvoy:
    """A fleet cannot support a move that only it could convoy: the adjudicator
    voids that support (DATC 6.D.31), so the menu must not offer it."""

    @staticmethod
    def _state(*units: Unit) -> GameState:
        return GameState(
            year=1901, season=Season.SPRING, phase_type=PhaseType.MOVEMENT,
            units=frozenset(units), ownership={},
        )

    @staticmethod
    def _support_code(state: GameState, move: str, support: str, *extra: str) -> ResultCode:
        orders = [parse_order(o, power="ENGLAND", map=_MAP) for o in (move, support, *extra)]
        resolution, _ = Game(map=_MAP, state=state).adjudicate(orders)
        return next(r.result for r in resolution.results if r.order == orders[1])

    def test_a_lone_fleet_is_not_offered_support_of_its_own_convoy(self) -> None:
        state = self._state(
            Unit(UnitKind.ARMY, "ENGLAND", Location("LON")),
            Unit(UnitKind.FLEET, "ENGLAND", Location("NTH")),
        )
        bucket = _assert_all_orders_valid(_MAP, state, "ENGLAND")["orders_by_unit"]["F NTH"]
        # Only the land move into YOR is left; NWY, BEL, DEN, HOL and EDI went.
        assert [o for o in bucket if o.startswith("F NTH S A LON - ")] == ["F NTH S A LON - YOR"]
        # The order the menu used to offer is VOID when adjudicated.
        code = self._support_code(state, "A LON - NWY VIA", "F NTH S A LON - NWY")
        assert code is ResultCode.VOID

    def test_another_fleet_that_could_carry_it_keeps_the_support(self) -> None:
        state = self._state(
            Unit(UnitKind.ARMY, "ENGLAND", Location("LON")),
            Unit(UnitKind.FLEET, "ENGLAND", Location("NTH")),
            Unit(UnitKind.FLEET, "ENGLAND", Location("ENG")),
        )
        data = _assert_all_orders_valid(_MAP, state, "ENGLAND")["orders_by_unit"]
        assert "F NTH S A LON - BEL" in data["F NTH"]  # ENG can carry it
        assert "F NTH S A LON - NWY" not in data["F NTH"]  # only through NTH
        assert "F ENG S A LON - BEL" in data["F ENG"]  # NTH can carry it
        code = self._support_code(
            state, "A LON - BEL VIA", "F NTH S A LON - BEL", "F ENG C A LON - BEL"
        )
        assert code is ResultCode.OK

    def test_an_army_supporter_is_unaffected(self) -> None:
        state = self._state(
            Unit(UnitKind.ARMY, "ENGLAND", Location("LON")),
            Unit(UnitKind.FLEET, "ENGLAND", Location("NTH")),
            Unit(UnitKind.ARMY, "ENGLAND", Location("HOL")),
        )
        bucket = _assert_all_orders_valid(_MAP, state, "ENGLAND")["orders_by_unit"]["A HOL"]
        assert "A HOL S A LON - BEL" in bucket

    def test_a_fleet_outside_the_route_is_unaffected(self) -> None:
        state = self._state(
            Unit(UnitKind.ARMY, "ENGLAND", Location("LON")),
            Unit(UnitKind.FLEET, "ENGLAND", Location("NTH")),
            Unit(UnitKind.FLEET, "ENGLAND", Location("HEL")),
            Unit(UnitKind.FLEET, "ENGLAND", Location("BEL")),
        )
        data = _assert_all_orders_valid(_MAP, state, "ENGLAND")["orders_by_unit"]
        assert "F HEL S A LON - HOL" in data["F HEL"]  # a sea fleet NTH can do without
        assert "F BEL S A LON - HOL" in data["F BEL"]  # a coastal fleet
        code = self._support_code(
            state, "A LON - HOL VIA", "F HEL S A LON - HOL", "F NTH C A LON - HOL"
        )
        assert code is ResultCode.OK


def test_eliminated_flag_marks_a_power_with_no_units_and_no_centres() -> None:
    state = _initial_movement_state()
    assert legal_orders_for_power(_MAP, state, "TURKEY")["eliminated"] is False
    gone = replace(
        state,
        units=frozenset(u for u in state.units if u.power != "TURKEY"),
        ownership={p: o for p, o in state.ownership.items() if o != "TURKEY"},
    )
    assert legal_orders_for_power(_MAP, gone, "TURKEY")["eliminated"] is True
    assert legal_orders_for_power(_MAP, gone, "FRANCE")["eliminated"] is False
    ended = replace(gone, status=GameStatus.COMPLETED)
    assert legal_orders_for_power(_MAP, ended, "TURKEY")["eliminated"] is False
