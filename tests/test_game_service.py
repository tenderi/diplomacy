"""M6 checkpoint A: the new-engine game service over state_json persistence."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from engine.orders.validation import ValidationResult
from engine.serialization import state_to_dict
from engine.types import DislodgedUnit, GameState, GameStatus, Location, PhaseType, Season, Unit, UnitKind
from persistence.game_repo import GameRepo
from rendering.map import Map
from rendering.order_overlay import orders_by_power_to_viz, resolution_dict_to_viz
from rendering.view_adapter import phase_info as build_phase_info
from rendering.view_adapter import svg_path_for_map_name, units_for_render
from server.game_service import GameOverError, GameService, OrderError

pytestmark = pytest.mark.database

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_NONTRIVIAL_PNG_BYTES = 5000  # a bare/near-empty board renders far smaller than this


@pytest.fixture
def service(temp_db):
    """A GameService bound to the test database."""
    session_factory = sessionmaker(bind=temp_db)
    return GameService(GameRepo(session_factory))


def _new_game(service) -> str:
    gid = f"gs-{uuid.uuid4().hex[:8]}"
    service.create_game(gid)
    return gid


def _kind_by_province(view: dict) -> dict:
    return {
        u["location"].split("/")[0]: u["kind"]
        for units in view["units_by_power"].values()
        for u in units
    }


def _render_resolution_png(service: GameService, gid: str) -> bytes:
    """Mirror ``server.api.routes.maps.generate_resolution_map`` without the
    FastAPI/db_service layer: render the board for whatever phase is current,
    with arrows for the last processed phase's resolution."""
    view = service.view(gid)
    resolution = service.last_resolution(gid)
    order_viz = resolution_dict_to_viz(resolution, _kind_by_province(view))
    svg_path = svg_path_for_map_name(view["map_name"])
    return Map.render_board_png_resolution(
        svg_path,
        units_for_render(view),
        order_viz,
        {"conflicts": [{"province": p, "result": "standoff"} for p in view["contested"]]},
        phase_info=build_phase_info(view, 0),
        supply_center_control=dict(view["ownership"]),
    )


class TestLifecycle:
    def test_create_and_view_opening(self, service):
        gid = _new_game(service)
        v = service.view(gid)
        assert v is not None
        assert v["phase"] == "S1901M"
        assert v["phase_type"] == "MOVEMENT"
        assert len(v["units"]) == 22
        assert v["ownership"]["PAR"] == "FRANCE"
        assert v["status"] == "ACTIVE"

    def test_submit_orders_validates(self, service):
        gid = _new_game(service)
        results = service.submit_orders(gid, "FRANCE", ["A PAR - BUR", "A PAR - MOS"])
        assert results[0]["ok"] is True  # PAR adjacent to BUR
        assert results[1]["ok"] is False  # PAR not adjacent to MOS
        pending = service.pending_orders_view(gid)
        assert pending == {"FRANCE": ["A PAR - BUR"]}  # only the legal one stored
        # Pending orders are secret: the public view never carries them.
        assert "orders" not in service.view(gid)

    def test_process_turn_advances_phase(self, service):
        gid = _new_game(service)
        service.submit_orders(gid, "FRANCE", ["A PAR - BUR"])
        out = service.process_turn(gid)
        assert out["phase"] == "F1901M"  # all-hold-ish spring -> fall movement
        v = service.view(gid)
        assert v["phase"] == "F1901M"
        assert service.pending_orders_view(gid) == {}  # pending cleared
        # France's Paris army advanced to Burgundy.
        provinces = {u["location"] for u in v["units"] if u["power"] == "FRANCE"}
        assert "BUR" in provinces and "PAR" not in provinces

    def test_process_turn_skips_a_stored_order_that_no_longer_parses(self, service):
        """A pending row the parser rejects (written by an older grammar, or by
        hand) must not fail the whole turn: that one unit holds, the rest move."""
        gid = _new_game(service)
        service.submit_orders(gid, "FRANCE", ["A PAR - BUR"])
        service._repo.modify_pending_orders(gid, lambda pending: {**pending, "GERMANY": ["A MUN ~~ nonsense"]})
        out = service.process_turn(gid)
        assert out["phase"] == "F1901M"
        units = {(u["power"], u["location"]) for u in service.view(gid)["units"]}
        assert ("FRANCE", "BUR") in units and ("GERMANY", "MUN") in units
        assert service.order_history(gid)["0"] == {"FRANCE": ["A PAR - BUR"], "GERMANY": ["A MUN ~~ nonsense"]}

    def test_coasted_fleet_move(self, service):
        gid = _new_game(service)
        # Russia's fleet at STP/SC can move to BOT (Gulf of Bothnia).
        results = service.submit_orders(gid, "RUSSIA", ["F STP/SC - BOT"])
        assert results[0]["ok"] is True

    def test_load_missing_game_returns_none(self, service):
        assert service.load("does-not-exist") is None
        assert service.view("does-not-exist") is None


class TestResolutionPersistence:
    """process_turn stores the adjudication for later resolution-map rendering."""

    def test_last_resolution_none_before_first_turn(self, service):
        gid = _new_game(service)
        assert service.last_resolution(gid) is None

    def test_process_turn_persists_resolution(self, service):
        gid = _new_game(service)
        service.submit_orders(gid, "FRANCE", ["A PAR - BUR"])
        service.process_turn(gid)
        res = service.last_resolution(gid)
        assert res is not None
        assert "results" in res and len(res["results"]) >= 1
        # The stored resolution round-trips through serialization and names the move.
        moves = [
            r for r in res["results"]
            if r["order"].get("type") == "MOVE" and r["order"].get("dest") == "BUR"
        ]
        assert moves and moves[0]["result"] == "OK"

    def test_pending_orders_parsed_roundtrips(self, service):
        gid = _new_game(service)
        service.submit_orders(gid, "FRANCE", ["A PAR - BUR", "A MAR S A PAR - BUR"])
        parsed = service.pending_orders_parsed(gid)
        assert set(parsed.keys()) == {"FRANCE"}
        assert len(parsed["FRANCE"]) == 2


class TestOrderDisplay:
    """view() echoes pending orders with unit letters matching the board."""

    def test_fleet_at_non_split_province_displays_as_fleet(self, service):
        gid = _new_game(service)
        # France's fleet sits at BRE, a non-split-coast province. Stored via
        # format_order it would read "A BRE H"; the view must correct it to "F".
        service.submit_orders(gid, "FRANCE", ["F BRE H"])
        assert service.pending_orders_view(gid)["FRANCE"] == ["F BRE H"]

    def test_army_order_still_displays_as_army(self, service):
        gid = _new_game(service)
        service.submit_orders(gid, "FRANCE", ["A PAR - BUR"])
        assert service.pending_orders_view(gid)["FRANCE"] == ["A PAR - BUR"]


class TestOrderHistory:
    """process_turn accumulates submitted orders into a per-turn history."""

    def test_history_empty_before_first_turn(self, service):
        gid = _new_game(service)
        assert service.order_history(gid) == {}

    def test_history_accumulates_per_turn_with_truthful_letters(self, service):
        gid = _new_game(service)
        service.submit_orders(gid, "FRANCE", ["A PAR - BUR", "F BRE H"])
        service.submit_orders(gid, "GERMANY", ["A MUN - RUH"])
        service.process_turn(gid)  # records turn 0
        service.submit_orders(gid, "FRANCE", ["A BUR - MAR"])
        service.process_turn(gid)  # records turn 1

        history = service.order_history(gid)
        assert set(history.keys()) == {"0", "1"}
        # Fleet at a non-split province is recorded as F, not A.
        assert history["0"]["FRANCE"] == ["A PAR - BUR", "F BRE H"]
        assert history["0"]["GERMANY"] == ["A MUN - RUH"]
        assert history["1"]["FRANCE"] == ["A BUR - MAR"]

    def test_history_skips_powers_with_no_orders(self, service):
        gid = _new_game(service)
        service.submit_orders(gid, "FRANCE", ["A PAR - BUR"])
        service.process_turn(gid)
        assert list(service.order_history(gid)["0"].keys()) == ["FRANCE"]


class TestMapRenderingSmoke:
    """V4 end-to-end smoke test: create -> submit -> orders map -> process ->
    resolution map, on the standard opening. Extends the resolution-persistence
    coverage above with the actual PNG-rendering leg of the pipeline."""

    def test_create_submit_orders_map_process_resolution_map(self, service):
        gid = _new_game(service)
        service.submit_orders(gid, "FRANCE", ["A PAR - BUR", "A MAR S A PAR - BUR"])
        service.submit_orders(gid, "GERMANY", ["A MUN H"])

        view = service.view(gid)
        order_viz = orders_by_power_to_viz(
            service.pending_orders_parsed(gid), _kind_by_province(view)
        )
        svg_path = svg_path_for_map_name(view["map_name"])
        orders_png = Map.render_board_png_orders(
            svg_path,
            units_for_render(view),
            order_viz,
            phase_info=build_phase_info(view, 0),
            supply_center_control=dict(view["ownership"]),
        )
        assert orders_png[:8] == _PNG_MAGIC
        assert len(orders_png) > _NONTRIVIAL_PNG_BYTES

        service.process_turn(gid)
        resolution_png = _render_resolution_png(service, gid)
        assert resolution_png[:8] == _PNG_MAGIC
        assert len(resolution_png) > _NONTRIVIAL_PNG_BYTES


class TestResolutionMapAcrossPhases:
    """V4 task 3: resolution maps for retreat and adjustment phases.

    Rather than playing the full 34-unit standard opening for several turns
    hoping for an organic dislodgement, this drives a hand-built minimal
    ``GameState`` through ``GameService.restore_snapshot`` -- a real, public
    entry point (also used by the snapshot-restore feature) -- so the guaranteed
    dislodge/build scenario below is small enough to reason about by hand while
    still exercising the genuine ``GameService.process_turn`` -> engine
    adjudicator -> ``resolution_dict_to_viz`` -> renderer pipeline throughout.

    Layout: FRANCE (A BUR, A RUH) attacks GERMANY's A MUN with support from RUH
    (2 vs 1 -> dislodged, retreats to SIL). GERMANY's second unit (A BER) and
    FRANCE's single starting center (PAR) are only there so neither power is
    wiped out or hits a 0-center edge case; after MUN changes hands at the Fall
    recompute, GERMANY has 2 units but 1 center and must disband one in
    ``W1901A``.
    """

    def _setup(self, service: GameService) -> str:
        gid = _new_game(service)
        state = GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "FRANCE", Location("BUR")),
                Unit(UnitKind.ARMY, "FRANCE", Location("RUH")),
                Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
                Unit(UnitKind.ARMY, "GERMANY", Location("BER")),
            }),
            ownership={"PAR": "FRANCE", "MUN": "GERMANY", "BER": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901M")
        return gid

    def test_retreat_and_adjustment_resolution_maps_render(self, service):
        gid = self._setup(service)

        # -- Spring movement: FRANCE dislodges GERMANY's A MUN. --------------
        service.submit_orders(gid, "FRANCE", ["A BUR - MUN", "A RUH S A BUR - MUN"])
        service.submit_orders(gid, "GERMANY", ["A MUN H", "A BER H"])
        out = service.process_turn(gid)
        assert out["phase"] == "S1901R"

        view = service.view(gid)
        dislodged = {d["unit"]["location"]: d for d in view["dislodged"]}
        assert "MUN" in dislodged
        assert "SIL" in dislodged["MUN"]["retreats"]

        # Sitting in the retreat phase, the resolution map shows the movement
        # that caused it (the dislodged unit's marker, per the pre-existing
        # dislodged-position logic in overlays.py).
        movement_resolution_png = _render_resolution_png(service, gid)
        assert movement_resolution_png[:8] == _PNG_MAGIC
        assert len(movement_resolution_png) > _NONTRIVIAL_PNG_BYTES

        # -- Retreat: GERMANY retreats MUN's unit to SIL. --------------------
        service.submit_orders(gid, "GERMANY", ["A MUN R SIL"])
        out = service.process_turn(gid)
        assert out["phase"] == "F1901M"

        # Now the last resolution is the retreat itself -- exercises the
        # "retreat" branch of resolution_dict_to_viz/_draw_retreat_order.
        retreat_resolution_png = _render_resolution_png(service, gid)
        assert retreat_resolution_png[:8] == _PNG_MAGIC
        assert len(retreat_resolution_png) > _NONTRIVIAL_PNG_BYTES

        view = service.view(gid)
        provinces = {u["location"] for u in view["units"] if u["power"] == "GERMANY"}
        assert provinces == {"SIL", "BER"}

        # -- Fall movement: both sides hold; MUN's ownership flips to FRANCE. -
        service.submit_orders(gid, "FRANCE", ["A MUN H", "A RUH H"])
        service.submit_orders(gid, "GERMANY", ["A SIL H", "A BER H"])
        out = service.process_turn(gid)
        assert out["phase"] == "W1901A"  # GERMANY: 2 units, 1 center -> must disband

        view = service.view(gid)
        assert view["ownership"]["MUN"] == "FRANCE"

        fall_resolution_png = _render_resolution_png(service, gid)
        assert fall_resolution_png[:8] == _PNG_MAGIC
        assert len(fall_resolution_png) > _NONTRIVIAL_PNG_BYTES

        # -- Adjustment: GERMANY disbands the extra unit. --------------------
        service.submit_orders(gid, "GERMANY", ["D A SIL"])
        out = service.process_turn(gid)
        assert out["phase"] == "S1902M"

        # Exercises the "destroy" branch of resolution_dict_to_viz for a real
        # adjustment-phase (Disband) result, not a hand-built Resolution.
        adjustment_resolution_png = _render_resolution_png(service, gid)
        assert adjustment_resolution_png[:8] == _PNG_MAGIC
        assert len(adjustment_resolution_png) > _NONTRIVIAL_PNG_BYTES

        view = service.view(gid)
        provinces = {u["location"] for u in view["units"] if u["power"] == "GERMANY"}
        assert provinces == {"BER"}


class TestDrawVoteAndConcede:
    """D3/C3: GameService.submit_draw_vote/get_draw_votes/concede, driven the way
    TestResolutionMapAcrossPhases drives process_turn -- a small hand-built
    ``GameState`` via ``restore_snapshot``, then real service calls end to end."""

    def _three_power_stalemate(self, service: GameService) -> str:
        """FRANCE, GERMANY, RUSSIA each hold one unit/center; every other
        standard power has neither, so it's already eliminated -- exercising
        the "eliminated powers excluded from quorum" rule for free."""
        gid = _new_game(service)
        state = GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=frozenset(
                {
                    Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
                    Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
                    Unit(UnitKind.ARMY, "RUSSIA", Location("MOS")),
                }
            ),
            ownership={"PAR": "FRANCE", "MUN": "GERMANY", "MOS": "RUSSIA"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901M")
        return gid

    def test_unanimous_draw_vote_completes_game(self, service):
        gid = self._three_power_stalemate(service)

        r1 = service.submit_draw_vote(gid, "france", True)
        assert r1["status"] == "recorded"
        assert r1["quorum_reached"] is False
        r2 = service.submit_draw_vote(gid, "GERMANY", True)
        assert r2["quorum_reached"] is False
        r3 = service.submit_draw_vote(gid, "RUSSIA", True)
        assert r3["status"] == "completed"
        assert r3["quorum_reached"] is True
        assert r3["game_status"] == "COMPLETED"
        assert sorted(r3["winners"]) == ["FRANCE", "GERMANY", "RUSSIA"]

        view = service.view(gid)
        assert view["status"] == "COMPLETED"
        assert view["winners"] == ["FRANCE", "GERMANY", "RUSSIA"]

    def test_holdout_keeps_game_active(self, service):
        gid = self._three_power_stalemate(service)
        service.submit_draw_vote(gid, "FRANCE", True)
        service.submit_draw_vote(gid, "GERMANY", True)
        # RUSSIA never votes -- quorum never reached.

        status = service.get_draw_votes(gid)
        assert status["required"] == ["FRANCE", "GERMANY", "RUSSIA"]
        assert status["votes"] == ["FRANCE", "GERMANY"]
        assert status["missing"] == ["RUSSIA"]
        assert status["quorum_reached"] is False

        view = service.view(gid)
        assert view["status"] == "ACTIVE"
        assert view["winners"] is None

    def test_no_vote_removes_a_previous_yes(self, service):
        gid = self._three_power_stalemate(service)
        service.submit_draw_vote(gid, "FRANCE", True)
        r = service.submit_draw_vote(gid, "FRANCE", False)
        assert r["votes"] == []
        assert service.get_draw_votes(gid)["votes"] == []

    def test_eliminated_powers_excluded_from_quorum(self, service):
        """Only FRANCE and GERMANY hold anything -- the other five standard
        powers (including RUSSIA here) are eliminated and must not be required
        to vote, nor able to block quorum by staying silent."""
        gid = _new_game(service)
        state = GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=frozenset(
                {
                    Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
                    Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
                }
            ),
            ownership={"PAR": "FRANCE", "MUN": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901M")

        status = service.get_draw_votes(gid)
        assert status["required"] == ["FRANCE", "GERMANY"]

        service.submit_draw_vote(gid, "FRANCE", True)
        r = service.submit_draw_vote(gid, "GERMANY", True)
        assert r["quorum_reached"] is True
        assert sorted(r["winners"]) == ["FRANCE", "GERMANY"]

    def test_draw_votes_cleared_when_a_turn_is_processed(self, service):
        gid = self._three_power_stalemate(service)
        service.submit_draw_vote(gid, "FRANCE", True)
        assert service.get_draw_votes(gid)["votes"] == ["FRANCE"]

        service.submit_orders(gid, "FRANCE", ["A PAR H"])
        service.submit_orders(gid, "GERMANY", ["A MUN H"])
        service.submit_orders(gid, "RUSSIA", ["A MOS H"])
        service.process_turn(gid)

        # The vote was scoped to S1901M; it does not carry over to F1901M.
        assert service.get_draw_votes(gid)["votes"] == []

    def test_concede_does_not_end_the_game(self, service):
        gid = _new_game(service)
        state = GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=frozenset(
                {
                    Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
                    Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
                    Unit(UnitKind.ARMY, "RUSSIA", Location("BUR")),
                }
            ),
            ownership={"PAR": "FRANCE", "MUN": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901M")

        result = service.concede(gid, "germany")
        assert result["status"] == "ok"
        assert result["power"] == "GERMANY"
        assert result["game_status"] == "ACTIVE"
        # Units *and* centers go (Track M): with neither, GERMANY is eliminated
        # at once. Before, MUN stayed German and the engine owed GERMANY a
        # build at the next Winter -- a way back into a game it had left.
        assert result["eliminated"] is True

        view = service.view(gid)
        assert view["status"] == "ACTIVE"
        assert "GERMANY" not in {u["power"] for u in view["units"]}
        assert "MUN" not in view["ownership"]  # neutral, like BEL at game start
        assert view["ownership"]["PAR"] == "FRANCE"  # nobody else's centers move

        # RUSSIA marches into the now-empty MUN and holds through Fall.
        service.submit_orders(gid, "FRANCE", ["A PAR H"])
        service.submit_orders(gid, "RUSSIA", ["A BUR - MUN"])
        out = service.process_turn(gid)
        assert out["phase"] == "F1901M"

        service.submit_orders(gid, "FRANCE", ["A PAR H"])
        service.submit_orders(gid, "RUSSIA", ["A MUN H"])
        service.process_turn(gid)

        # Fall settled: the neutral MUN is captured by RUSSIA the normal way.
        game = service.load(gid)
        assert game.state.ownership["MUN"] == "RUSSIA"
        assert "GERMANY" in game.eliminated_powers()
        assert game.state.status is GameStatus.ACTIVE  # concede never ends the game

    def test_conceded_power_gets_no_builds_and_is_not_waited_on(self, service):
        """The loophole itself: S1901M concede -> W1901A must not owe FRANCE a
        build, list it as missing, or accept one from it."""
        gid = _new_game(service)
        state = GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=frozenset(
                {
                    Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
                    Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
                    Unit(UnitKind.ARMY, "ITALY", Location("ROM")),
                }
            ),
            # ITALY owns two centers but has one unit, so a real W1901A happens.
            ownership={"PAR": "FRANCE", "MUN": "GERMANY", "ROM": "ITALY", "NAP": "ITALY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901M")
        service.concede(gid, "FRANCE")
        for _ in ("spring", "fall"):
            service.submit_orders(gid, "GERMANY", ["A MUN H"])
            service.submit_orders(gid, "ITALY", ["A ROM H"])
            out = service.process_turn(gid)
        assert out["phase"] == "W1901A"

        status = service.orders_status(gid)
        assert status["active_powers"] == ["ITALY"]
        assert "FRANCE" not in status["missing"]
        results = service.submit_orders(gid, "FRANCE", ["BUILD A PAR"])
        assert results[0]["ok"] is False
        assert results[0]["reason"] == "FRANCE has no build to make: 0 supply centres, 0 units"

    def test_a_power_awaiting_its_retreat_votes_in_and_shares_a_draw(self, service):
        """GERMANY's only unit is dislodged in S1901R. It may still retreat and
        survive, so it must be asked -- counting only ``state.units`` let
        FRANCE alone draw the game and leave GERMANY out of the result."""
        gid = _new_game(service)
        german = Unit(UnitKind.ARMY, "GERMANY", Location("MUN"))
        state = GameState(
            1901, Season.SPRING, PhaseType.RETREAT,
            units=frozenset({Unit(UnitKind.ARMY, "FRANCE", Location("MUN"))}),
            ownership={"PAR": "FRANCE"},
            dislodged=(DislodgedUnit(german, "BUR", (Location("BOH"),)),),
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901R")
        assert service.submit_draw_vote(gid, "FRANCE", True)["quorum_reached"] is False
        done = service.submit_draw_vote(gid, "GERMANY", True)
        assert done["quorum_reached"] is True
        assert done["winners"] == ["FRANCE", "GERMANY"]

    def test_conceding_in_a_retreat_phase_takes_the_dislodged_units_too(self, service):
        """Left behind, FRANCE's dislodged army kept it "missing" in S1901R: the
        table waited on retreat orders from a player who had left."""
        gid = _new_game(service)
        french = Unit(UnitKind.ARMY, "FRANCE", Location("BUR"))
        state = GameState(
            1901, Season.SPRING, PhaseType.RETREAT,
            units=frozenset({
                Unit(UnitKind.ARMY, "GERMANY", Location("BUR")),
                Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
            }),
            ownership={"PAR": "FRANCE", "MUN": "GERMANY"},
            dislodged=(DislodgedUnit(french, "MUN", (Location("PIC"), Location("GAS"))),),
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901R")
        assert service.orders_status(gid)["missing"] == ["FRANCE"]
        service.concede(gid, "FRANCE")
        assert service.view(gid)["dislodged"] == []
        assert service.orders_status(gid)["active_powers"] == []

    def test_concede_clears_the_conceding_powers_pending_orders_and_vote(self, service):
        gid = self._three_power_stalemate(service)
        service.submit_orders(gid, "GERMANY", ["A MUN H"])
        service.submit_draw_vote(gid, "GERMANY", True)

        service.concede(gid, "GERMANY")

        assert service.pending_orders_view(gid).get("GERMANY", []) == []
        assert service.get_draw_votes(gid)["votes"] == []


class TestPhaseAwareOrders:
    """Track K: orders that do not belong to the current phase are refused at
    submit time with a reason, and ``orders_status`` only waits on powers that
    actually have something to order this phase.

    Same hand-built two-power layout as ``TestResolutionMapAcrossPhases``:
    FRANCE dislodges GERMANY's A MUN in S1901M, so S1901R has exactly one
    dislodged unit (Germany's) and FRANCE has nothing to retreat.
    """

    def _setup(self, service: GameService) -> str:
        gid = _new_game(service)
        state = GameState(
            year=1901,
            season=Season.SPRING,
            phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "FRANCE", Location("BUR")),
                Unit(UnitKind.ARMY, "FRANCE", Location("RUH")),
                Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
                Unit(UnitKind.ARMY, "GERMANY", Location("BER")),
            }),
            ownership={"PAR": "FRANCE", "MUN": "GERMANY", "BER": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901M")
        return gid

    def _to_retreat_phase(self, service: GameService) -> str:
        gid = self._setup(service)
        service.submit_orders(gid, "FRANCE", ["A BUR - MUN", "A RUH S A BUR - MUN"])
        service.submit_orders(gid, "GERMANY", ["A MUN H", "A BER H"])
        assert service.process_turn(gid)["phase"] == "S1901R"
        return gid

    def test_build_typed_during_movement_is_refused_with_the_phase(self, service):
        gid = self._setup(service)
        # PAR is a vacant, owned French home centre: the only thing wrong with
        # this build is *when* it was typed. Before Track K it was accepted,
        # stored, listed as pending, and dropped by the movement adjudicator.
        results = service.submit_orders(gid, "FRANCE", ["BUILD A PAR", "WAIVE"])
        assert [r["ok"] for r in results] == [False, False]
        assert "movement phase (S1901M)" in results[0]["reason"]
        assert "movement phase (S1901M)" in results[1]["reason"]
        assert service.pending_orders_view(gid).get("FRANCE", []) == []

    def test_move_typed_during_retreat_is_refused_with_the_phase(self, service):
        gid = self._to_retreat_phase(service)
        results = service.submit_orders(gid, "FRANCE", ["A RUH - KIE", "A MUN H"])
        assert [r["ok"] for r in results] == [False, False]
        assert "retreat phase (S1901R)" in results[0]["reason"]
        assert "FRANCE has nothing to order this phase" in results[0]["reason"]
        # The real retreat still goes through, so the gate is not over-eager.
        results = service.submit_orders(gid, "GERMANY", ["A MUN R SIL"])
        assert results == [{"order": "A MUN R SIL", "ok": True, "reason": None, "stored": "A MUN R SIL", "notes": []}]

    def test_orders_status_waits_only_on_the_dislodged_power(self, service):
        gid = self._to_retreat_phase(service)
        status = service.orders_status(gid)
        assert status["phase"] == "S1901R"
        # FRANCE has two units on the board but nothing to retreat: it must
        # not be "missing" (and ``require_all`` must not block on it).
        assert status["active_powers"] == ["GERMANY"]
        assert status["missing"] == ["GERMANY"]
        service.submit_orders(gid, "GERMANY", ["A MUN R SIL"])
        assert service.orders_status(gid)["missing"] == []

    def test_orders_status_tells_nothing_to_do_and_empty_lists_from_submitted(self, service):
        """BA7: a power with nothing to retreat, or whose every order was
        refused, has an empty ``pending_orders`` entry -- and was listed as
        submitted, so the bot's /status showed it "✅ Submitted"."""
        gid = self._to_retreat_phase(service)
        service.submit_orders(gid, "FRANCE", ["A RUH - KIE"])   # nothing to retreat: refused
        service.submit_orders(gid, "GERMANY", ["A MUN - KIE"])  # a move, not a retreat: refused
        assert service.pending_orders_view(gid) == {"FRANCE": [], "GERMANY": []}
        status = service.orders_status(gid)
        assert (status["submitted"], status["missing"], status["nothing_to_do"], status["incomplete"]) == (
            [], ["GERMANY"], ["FRANCE"], []
        )
        service.submit_orders(gid, "GERMANY", ["A MUN R SIL"])
        status = service.orders_status(gid)
        assert (status["submitted"], status["missing"], status["nothing_to_do"]) == (["GERMANY"], [], ["FRANCE"])

    def test_orders_status_in_adjustment_waits_only_on_powers_with_a_delta(self, service):
        gid = self._to_retreat_phase(service)
        service.submit_orders(gid, "GERMANY", ["A MUN R SIL"])
        assert service.process_turn(gid)["phase"] == "F1901M"
        # Fall: everyone holds. MUN is now French-occupied and is captured at
        # the Fall recompute: FRANCE 2 units / 2 centres (PAR, MUN), GERMANY
        # 2 units / 1 centre (BER) -> only GERMANY has an adjustment to make.
        service.submit_orders(gid, "FRANCE", ["A MUN H", "A RUH H"])
        service.submit_orders(gid, "GERMANY", ["A SIL H", "A BER H"])
        assert service.process_turn(gid)["phase"] == "W1901A"
        status = service.orders_status(gid)
        assert status["active_powers"] == ["GERMANY"]
        assert status["missing"] == ["GERMANY"]
        # A movement order typed into the build phase is refused, not waived.
        results = service.submit_orders(gid, "GERMANY", ["A SIL - MUN"])
        assert results[0]["ok"] is False
        assert "adjustment phase (W1901A)" in results[0]["reason"]


class TestGameOverGuard:
    """Track L: no write goes through on a COMPLETED game."""

    def _drawn(self, service: GameService) -> str:
        gid = _new_game(service)
        state = GameState(
            1901, Season.SPRING, PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
                Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
            }),
            ownership={"PAR": "FRANCE", "MUN": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901M")
        service.submit_draw_vote(gid, "FRANCE", True)
        assert service.submit_draw_vote(gid, "GERMANY", True)["quorum_reached"] is True
        return gid

    def test_every_write_raises_game_over_error(self, service):
        gid = self._drawn(service)
        with pytest.raises(GameOverError, match="drawn between FRANCE, GERMANY"):
            service.submit_orders(gid, "FRANCE", ["A PAR H"])
        with pytest.raises(GameOverError):
            service.process_turn(gid)
        with pytest.raises(GameOverError):
            service.submit_draw_vote(gid, "FRANCE", False)
        with pytest.raises(GameOverError):
            service.concede(gid, "FRANCE")
        # ...and the final board is exactly as the draw left it.
        view = service.view(gid)
        assert view["status"] == "COMPLETED"
        assert view["winners"] == ["FRANCE", "GERMANY"]
        assert len(view["units"]) == 2
        assert service.pending_orders_view(gid) == {}

    def test_game_over_error_is_not_an_order_error(self, service):
        # Routes map OrderError to 404 "not found"; a finished game is found.
        assert not issubclass(GameOverError, OrderError)

    def test_solo_win_message_names_the_winner(self, service):
        gid = _new_game(service)
        state = GameState(
            1901, Season.WINTER, PhaseType.ADJUSTMENT,
            units=frozenset({Unit(UnitKind.ARMY, "FRANCE", Location("PAR"))}),
            ownership={"PAR": "FRANCE"},
            status=GameStatus.COMPLETED,
            winners=frozenset({"FRANCE"}),
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="W1901A")
        with pytest.raises(GameOverError, match="won by FRANCE"):
            service.submit_orders(gid, "FRANCE", ["WAIVE"])

    def _two_power_board(self, service: GameService) -> str:
        gid = _new_game(service)
        state = GameState(
            1901, Season.SPRING, PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "FRANCE", Location("PAR")),
                Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
            }),
            ownership={"PAR": "FRANCE", "MUN": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="S1901M")
        service.submit_draw_vote(gid, "FRANCE", True)
        return gid

    def test_a_vote_that_loaded_before_a_concurrent_draw_is_refused(self, service):
        """GERMANY's deciding yes, sent twice at once: the second request loaded
        the board before the first one's draw committed. A draw keeps the phase
        code, so the phase check passed and the vote was recorded on the finished
        game, then announced as "GERMANY has voted ... (1/2 agreed)"."""
        gid = self._two_power_board(service)
        stale = service.load(gid)
        assert service.submit_draw_vote(gid, "GERMANY", True)["quorum_reached"] is True
        with patch.object(service, "load", side_effect=[stale, service.load(gid)]):
            with pytest.raises(GameOverError, match="drawn between FRANCE, GERMANY"):
                service.submit_draw_vote(gid, "GERMANY", True)
        assert service._repo.get_draw_votes(gid) == {}

    def test_two_deciding_votes_end_the_game_once(self, service):
        """Both requests recorded their vote before either saved the draw, so both
        reached quorum; the second save must not end the game again (and be
        announced again)."""
        gid = self._two_power_board(service)
        stale = service.load(gid)
        assert service.submit_draw_vote(gid, "GERMANY", True)["quorum_reached"] is True
        both = {"FRANCE": "yes", "GERMANY": "yes"}
        with (
            patch.object(service, "load", side_effect=[stale, service.load(gid)]),
            patch.object(service._repo, "modify_draw_votes", return_value=both),
        ):
            with pytest.raises(GameOverError, match="drawn between FRANCE, GERMANY"):
                service.submit_draw_vote(gid, "GERMANY", True)

    def test_orders_status_lists_nobody(self, service):
        gid = self._drawn(service)
        status = service.orders_status(gid)
        assert status["active_powers"] == []
        assert status["missing"] == []


class TestSplitCoastOrdersSurviveStorage:
    """Pending orders are stored as strings and re-parsed at adjudication, where
    the unit letter decides whether a destination coast is kept (an army's is
    dropped). They were stored without the board's kinds, so ``F MAO - SPA/NC``
    became ``A MAO - SPA/NC``, came back coastless and was VOID."""

    def _board(self, service: GameService, phase: PhaseType, **extra) -> str:
        gid = _new_game(service)
        state = GameState(
            1901, Season.SPRING, phase,
            units=frozenset({
                Unit(UnitKind.FLEET, "FRANCE", Location("MAO")),
                Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
            }),
            ownership={}, **extra,
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code=state.phase_name)
        return gid

    def test_fleet_move_from_the_sea_into_a_named_coast(self, service):
        gid = self._board(service, PhaseType.MOVEMENT)
        assert service.submit_orders(gid, "FRANCE", ["F MAO - SPA/NC"])[0]["ok"] is True
        assert service.pending_orders_view(gid)["FRANCE"] == ["F MAO - SPA/NC"]
        results = service.process_turn(gid)["resolution"]["results"]
        french = next(r for r in results if r["order"]["power"] == "FRANCE")
        assert (french["result"], french["order_str"]) == ("OK", "F MAO - SPA/NC")
        assert {"kind": "F", "power": "FRANCE", "location": "SPA/NC"} in service.view(gid)["units"]

    def test_fleet_retreat_from_the_sea_into_a_named_coast(self, service):
        gid = _new_game(service)
        fleet = Unit(UnitKind.FLEET, "FRANCE", Location("MAO"))
        state = GameState(
            1901, Season.SPRING, PhaseType.RETREAT,
            units=frozenset({Unit(UnitKind.FLEET, "ENGLAND", Location("MAO"))}),
            ownership={},
            dislodged=(DislodgedUnit(fleet, "NAO", (Location("SPA", "NC"), Location("SPA", "SC"))),),
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code=state.phase_name)
        assert service.submit_orders(gid, "FRANCE", ["F MAO R SPA/SC"])[0]["ok"] is True
        service.process_turn(gid)
        assert {"kind": "F", "power": "FRANCE", "location": "SPA/SC"} in service.view(gid)["units"]

    def test_fleet_move_from_a_coast_into_a_named_coast(self, service):
        gid = self._board(service, PhaseType.MOVEMENT)
        state = GameState(
            1901, Season.SPRING, PhaseType.MOVEMENT,
            units=frozenset({Unit(UnitKind.FLEET, "FRANCE", Location("POR"))}),
            ownership={},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code=state.phase_name)
        assert service.submit_orders(gid, "FRANCE", ["F POR - SPA/NC"])[0]["ok"] is True
        assert service.pending_orders_view(gid)["FRANCE"] == ["F POR - SPA/NC"]
        results = service.process_turn(gid)["resolution"]["results"]
        assert [(r["result"], r["order_str"]) for r in results] == [("OK", "F POR - SPA/NC")]
        assert service.view(gid)["units"] == [{"kind": "F", "power": "FRANCE", "location": "SPA/NC"}]


class TestOrdersNameTheUnitsCoast:
    """A fleet on a split-coast province may be ordered without its coast
    (``F STP - BOT`` for the fleet at ``STP/SC``), and the order is valid. It
    was stored as written, so the pending orders, the resolution's ``order_str``
    and the order history showed ``F STP - BOT`` (BO3). The stored order now
    names the coast the unit stands on."""

    def test_each_accepted_result_carries_the_stored_form(self, service):
        gid = _new_game(service)
        res = service.submit_orders(gid, "RUSSIA", ["F STP - BOT", "A MOS S F STP", "A WAR - XXX"])
        assert [r.get("stored") for r in res] == ["F STP/SC - BOT", "A MOS S F STP/SC", None]

    def test_a_move_written_without_the_fleets_coast_is_stored_with_it(self, service):
        gid = _new_game(service)
        assert service.submit_orders(gid, "RUSSIA", ["F STP - BOT", "A MOS S F STP"])[0]["ok"] is True
        assert service.pending_orders_view(gid)["RUSSIA"] == ["F STP/SC - BOT", "A MOS S F STP/SC"]
        results = service.process_turn(gid)["resolution"]["results"]
        russian = {r["order_str"]: r for r in results if r["order"]["power"] == "RUSSIA"}
        assert sorted(russian) == ["A MOS S F STP/SC", "A WAR H", "F SEV H", "F STP/SC - BOT"]
        assert russian["F STP/SC - BOT"]["order"] == {
            "type": "MOVE", "power": "RUSSIA", "unit": "STP/SC", "dest": "BOT", "via_convoy": False,
        }
        assert russian["F STP/SC - BOT"]["result"] == "OK"
        assert service.order_history(gid)["0"]["RUSSIA"] == ["F STP/SC - BOT", "A MOS S F STP/SC"]

    def test_supports_name_the_supported_fleets_coast(self, service):
        gid = _new_game(service)
        state = GameState(
            1901, Season.SPRING, PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.FLEET, "FRANCE", Location("SPA", "NC")),
                Unit(UnitKind.FLEET, "FRANCE", Location("MAO")),
                Unit(UnitKind.ARMY, "FRANCE", Location("GAS")),
            }),
            ownership={},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code=state.phase_name)
        results = service.submit_orders(gid, "FRANCE", ["F MAO S F SPA - POR", "A GAS S F SPA"])
        assert [r["ok"] for r in results] == [True, True]
        assert service.pending_orders_view(gid)["FRANCE"] == ["F MAO S F SPA/NC - POR", "A GAS S F SPA/NC"]

    def test_a_retreat_written_without_the_fleets_coast_is_stored_with_it(self, service):
        gid = _new_game(service)
        fleet = Unit(UnitKind.FLEET, "RUSSIA", Location("STP", "SC"))
        state = GameState(
            1901, Season.SPRING, PhaseType.RETREAT,
            units=frozenset({Unit(UnitKind.ARMY, "GERMANY", Location("STP"))}),
            ownership={},
            dislodged=(DislodgedUnit(fleet, "LVN", (Location("BOT"), Location("FIN"))),),
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code=state.phase_name)
        assert service.submit_orders(gid, "RUSSIA", ["F STP R BOT"])[0]["ok"] is True
        assert service.pending_orders_view(gid)["RUSSIA"] == ["F STP/SC R BOT"]
        results = service.process_turn(gid)["resolution"]["results"]
        assert [r["order_str"] for r in results] == ["F STP/SC R BOT"]

    def test_a_named_coast_and_an_unoccupied_support_target_are_kept_as_written(self, service):
        gid = _new_game(service)
        orders = ["F STP/SC - BOT", "A MOS S A UKR - WAR"]
        assert [r["ok"] for r in service.submit_orders(gid, "RUSSIA", orders)] == [True, True]
        assert service.pending_orders_view(gid)["RUSSIA"] == orders


class TestMergedAdjustmentOrders:
    def test_a_build_sent_after_a_waive_replaces_it(self, service):
        """The bot sends orders one at a time (merge). WAIVE then BUILD A PAR was
        stored as both; adjudicated in order, the waive took the only slot and
        the build was VOID."""
        gid = _new_game(service)
        state = GameState(
            1901, Season.WINTER, PhaseType.ADJUSTMENT,
            units=frozenset({Unit(UnitKind.ARMY, "FRANCE", Location("BUR"))}),
            ownership={"PAR": "FRANCE", "BUR": "FRANCE"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="W1901A")
        service.submit_orders(gid, "FRANCE", ["WAIVE"], merge=True)
        service.submit_orders(gid, "FRANCE", ["BUILD A PAR"], merge=True)
        assert service.pending_orders_view(gid)["FRANCE"] == ["BUILD A PAR"]
        results = service.process_turn(gid)["resolution"]["results"]
        assert [(r["order_str"], r["result"]) for r in results] == [("BUILD A PAR", "BUILD")]

    def _germany_one_build(self, service) -> str:
        """GERMANY: 3 centres, 2 units, KIE vacant -- one build."""
        gid = _new_game(service)
        state = GameState(
            1901, Season.WINTER, PhaseType.ADJUSTMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "GERMANY", Location("BER")),
                Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
            }),
            ownership={"BER": "GERMANY", "MUN": "GERMANY", "KIE": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="W1901A")
        return gid

    def test_a_build_sent_over_another_for_the_same_site_says_it_replaced_it(self, service):
        """BUILD F KIE over a stored BUILD A KIE came back with ``replaced: []`` and no
        note: the player was not told the earlier build was dropped."""
        gid = self._germany_one_build(service)
        assert service.submit_orders(gid, "GERMANY", ["BUILD A KIE"], merge=True)[0].get("replaced") is None
        result = service.submit_orders(gid, "GERMANY", ["BUILD F KIE"], merge=True)[0]
        assert result["ok"] is True
        assert result["replaced"] == ["BUILD A KIE"]
        assert result["note"] == "replaced BUILD A KIE (you may build 1)"
        assert service.pending_orders_view(gid)["GERMANY"] == ["BUILD F KIE"]
        # The same order again changes nothing and says nothing.
        again = service.submit_orders(gid, "GERMANY", ["BUILD F KIE"], merge=True)[0]
        assert "replaced" not in again and "note" not in again

    def _germany_owed_builds_with_no_site(self, service) -> str:
        """GERMANY: 5 centres, 2 units; BER and KIE occupied by its own units,
        MUN owned and occupied by France -- three builds owed, nowhere to build."""
        gid = _new_game(service)
        state = GameState(
            1901, Season.WINTER, PhaseType.ADJUSTMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "GERMANY", Location("BER")),
                Unit(UnitKind.FLEET, "GERMANY", Location("KIE")),
                Unit(UnitKind.ARMY, "FRANCE", Location("MUN")),
            }),
            ownership={"BER": "GERMANY", "KIE": "GERMANY", "MUN": "FRANCE",
                       "HOL": "GERMANY", "DEN": "GERMANY", "BEL": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="W1901A")
        return gid

    @pytest.mark.parametrize("merge", [False, True])
    def test_a_waive_with_no_free_home_centre_is_an_accepted_no_op(self, service, merge):
        """A WAIVE from a power owed builds with nowhere to build was refused
        with "GERMANY has 0 builds; 1 build/waive submitted". It is accepted
        and says the builds are waived anyway; nothing is stored."""
        gid = self._germany_owed_builds_with_no_site(service)
        results = service.submit_orders(gid, "GERMANY", ["WAIVE", "WAIVE"], merge=merge)
        assert [(r["ok"], r["reason"], r["stored"], r["note"]) for r in results] == [
            (True, None, None, "nothing to waive: you have no free home centre of your own "
             "to build on, so your builds are waived anyway"),
        ] * 2
        assert service.pending_orders_view(gid).get("GERMANY", []) == []
        assert "GERMANY" in service.orders_status(gid)["nothing_to_do"]

    @pytest.mark.parametrize(
        ("order", "reason"),
        [
            ("BUILD A BER", "BER is occupied"),
            ("A BER B", "BER is occupied"),
            ("BUILD F KIE", "KIE is occupied"),
            ("BUILD A MUN", "MUN is not currently owned by GERMANY"),
            ("BUILD A HOL", "HOL is not a home supply center of GERMANY"),
        ],
    )
    def test_a_build_with_no_free_home_centre_is_refused_with_the_reason(self, service, order, reason):
        """The reported "build accepted with no free home centre": refused, and why."""
        gid = self._germany_owed_builds_with_no_site(service)
        result = service.submit_orders(gid, "GERMANY", [order], merge=True)[0]
        assert (result["ok"], result["reason"]) == (False, reason)
        assert service.pending_orders_view(gid).get("GERMANY", []) == []

    def test_a_kept_stored_build_replaced_at_the_same_site_is_reported_too(self, service):
        """DAIDE's ``keep_stored`` path also drops a stored build for the same site."""
        gid = self._germany_one_build(service)
        service.submit_orders(gid, "GERMANY", ["BUILD A KIE"], merge=True)
        result = service.submit_orders(gid, "GERMANY", ["BUILD F KIE"], merge=True, keep_stored=True)[0]
        assert result["ok"] is True
        assert result["replaced"] == ["BUILD A KIE"]
        assert result["note"] == "replaced BUILD A KIE (you may build 1)"

    def test_a_waive_sent_after_a_build_replaces_it(self, service):
        """BUILD F KIE then WAIVE was stored as both: the build happened and
        the waive was VOID. The later order stands, as with build-after-waive."""
        gid = self._germany_one_build(service)
        service.submit_orders(gid, "GERMANY", ["BUILD F KIE"], merge=True)
        assert service.submit_orders(gid, "GERMANY", ["WAIVE"], merge=True)[0]["ok"] is True
        assert service.pending_orders_view(gid)["GERMANY"] == ["WAIVE"]
        results = service.process_turn(gid)["resolution"]["results"]
        assert [(r["order_str"], r["result"]) for r in results] == [("WAIVE", "WAIVE")]

    def test_a_waive_the_power_did_not_order_is_marked_unordered(self, service):
        """DP3: an unused build reads differently from a deliberate waive, so the
        stored result marks the engine's waive ``unordered`` and leaves the power's own."""
        gid = _new_game(service)
        state = GameState(
            1901, Season.WINTER, PhaseType.ADJUSTMENT,
            units=frozenset({Unit(UnitKind.ARMY, "GERMANY", Location("MUN"))}),
            ownership={"BER": "GERMANY", "MUN": "GERMANY", "KIE": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="W1901A")
        service.submit_orders(gid, "GERMANY", ["WAIVE"])
        results = service.process_turn(gid)["resolution"]["results"]
        assert [(r["result"], r.get("unordered", False)) for r in results] == [("WAIVE", False), ("WAIVE", True)]
        stored = service.last_resolution_view(gid)["results"]
        assert [r.get("unordered", False) for r in stored] == [False, True]

    def test_merged_orders_never_exceed_the_slots(self, service):
        """Two builds owed: a third merged order displaces the oldest build."""
        gid = _new_game(service)
        state = GameState(
            1901, Season.WINTER, PhaseType.ADJUSTMENT,
            units=frozenset({Unit(UnitKind.ARMY, "GERMANY", Location("MUN"))}),
            ownership={"BER": "GERMANY", "MUN": "GERMANY", "KIE": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="W1901A")
        service.submit_orders(gid, "GERMANY", ["BUILD A BER"], merge=True)
        service.submit_orders(gid, "GERMANY", ["WAIVE"], merge=True)
        assert service.pending_orders_view(gid)["GERMANY"] == ["BUILD A BER", "WAIVE"]
        service.submit_orders(gid, "GERMANY", ["BUILD F KIE"], merge=True)
        assert service.pending_orders_view(gid)["GERMANY"] == ["BUILD A BER", "BUILD F KIE"]
        service.submit_orders(gid, "GERMANY", ["WAIVE"], merge=True)
        assert service.pending_orders_view(gid)["GERMANY"] == ["BUILD F KIE", "WAIVE"]

    def test_merged_disbands_never_exceed_the_count(self, service):
        """One disband owed: a second merged disband replaces the first."""
        gid = _new_game(service)
        state = GameState(
            1901, Season.WINTER, PhaseType.ADJUSTMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "GERMANY", Location("BER")),
                Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
            }),
            ownership={"BER": "GERMANY"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="W1901A")
        service.submit_orders(gid, "GERMANY", ["D A BER"], merge=True)
        service.submit_orders(gid, "GERMANY", ["D A MUN"], merge=True)
        assert service.pending_orders_view(gid)["GERMANY"] == ["D A MUN"]


class TestAdjustmentCounts:
    """Each repro from an agent's play-through: accepted (``ok``), then VOID at
    adjudication. Validation now holds a submission to what the power owes."""

    def _standard_winter(self, service, ownership: dict[str, str], units: list[Unit]) -> str:
        gid = _new_game(service)
        state = GameState(1901, Season.WINTER, PhaseType.ADJUSTMENT, units=frozenset(units), ownership=ownership)
        service.restore_snapshot(gid, state_to_dict(state), phase_code="W1901A")
        return gid

    def test_build_at_delta_zero(self, service):
        gid = self._standard_winter(
            service,
            {"VIE": "AUSTRIA", "BUD": "AUSTRIA"},
            [Unit(UnitKind.ARMY, "AUSTRIA", Location("VIE")), Unit(UnitKind.ARMY, "AUSTRIA", Location("GAL"))],
        )
        assert service.submit_orders(gid, "AUSTRIA", ["BUILD A BUD"]) == [{
            "order": "BUILD A BUD", "ok": False,
            "reason": "AUSTRIA has no build to make: 2 supply centres, 2 units",
            "notes": [{
                "kind": "impossible", "code": "no_build_due",
                "text": "no build is due: you have 2 supply centres and 2 units",
            }],
        }]
        assert service.pending_orders_view(gid).get("AUSTRIA", []) == []

    def test_two_builds_for_one_slot(self, service):
        gid = self._standard_winter(
            service,
            {"LON": "ENGLAND", "EDI": "ENGLAND", "LVP": "ENGLAND"},
            [Unit(UnitKind.ARMY, "ENGLAND", Location("LVP")), Unit(UnitKind.FLEET, "ENGLAND", Location("NTH"))],
        )
        assert service.submit_orders(gid, "ENGLAND", ["BUILD F LON", "BUILD A EDI"]) == [
            {"order": "BUILD F LON", "ok": True, "reason": None, "stored": "BUILD F LON", "notes": []},
            {"order": "BUILD A EDI", "ok": False, "reason": "ENGLAND has 1 build; 2 builds/waives submitted", "notes": []},
        ]
        assert service.pending_orders_view(gid)["ENGLAND"] == ["BUILD F LON"]

    def test_disband_when_builds_are_owed(self, service):
        gid = self._standard_winter(
            service,
            {"BER": "GERMANY", "KIE": "GERMANY", "MUN": "GERMANY", "DEN": "GERMANY"},
            [Unit(UnitKind.FLEET, "GERMANY", Location("DEN")), Unit(UnitKind.ARMY, "GERMANY", Location("MUN"))],
        )
        assert service.submit_orders(gid, "GERMANY", ["F DEN D"]) == [{
            "order": "F DEN D", "ok": False,
            "reason": "GERMANY has no unit to disband (4 supply centres, 2 units); it may build 2 units",
            "notes": [],
        }]

    def test_two_waives_for_one_slot(self, service):
        gid = self._standard_winter(
            service,
            {"ANK": "TURKEY", "CON": "TURKEY", "SMY": "TURKEY"},
            [Unit(UnitKind.ARMY, "TURKEY", Location("CON")), Unit(UnitKind.FLEET, "TURKEY", Location("BLA"))],
        )
        assert service.submit_orders(gid, "TURKEY", ["WAIVE", "WAIVE"]) == [
            {"order": "WAIVE", "ok": True, "reason": None, "stored": "WAIVE", "notes": []},
            {"order": "WAIVE", "ok": False, "reason": "TURKEY has 1 build; 2 builds/waives submitted", "notes": []},
        ]
        assert service.pending_orders_view(gid)["TURKEY"] == ["WAIVE"]

    def test_builds_capped_at_the_free_home_sites(self, service):
        """Three centres up but one vacant home centre: one build/waive, as
        ``legal_orders`` reports in ``adjustment.slots``."""
        gid = self._standard_winter(
            service,
            {"PAR": "FRANCE", "BRE": "FRANCE", "MAR": "FRANCE", "SPA": "FRANCE", "POR": "FRANCE", "BEL": "FRANCE"},
            [Unit(UnitKind.ARMY, "FRANCE", Location(p)) for p in ("PAR", "MAR", "BUR")],
        )
        results = service.submit_orders(gid, "FRANCE", ["BUILD F BRE", "WAIVE"])
        assert [r["reason"] for r in results] == [None, "FRANCE has 1 build; 2 builds/waives submitted"]

    def test_too_many_disbands(self, service):
        gid = self._standard_winter(
            service,
            {"BER": "GERMANY"},
            [Unit(UnitKind.ARMY, "GERMANY", Location("BER")), Unit(UnitKind.ARMY, "GERMANY", Location("MUN"))],
        )
        results = service.submit_orders(gid, "GERMANY", ["D A BER", "D A MUN"])
        assert [r["reason"] for r in results] == [None, "GERMANY has 1 disband; 2 disbands submitted"]
        assert service.pending_orders_view(gid)["GERMANY"] == ["D A BER"]


class TestTwoOrdersForOneUnitInOneSubmission:
    """Both were stored, and the adjudicator kept one without a word -- the last
    move, but the *first* build. Now the later one stands and the earlier is
    reported as replaced."""

    def test_the_later_move_stands(self, service):
        gid = _new_game(service)
        results = service.submit_orders(gid, "FRANCE", ["A PAR - BUR", "A PAR H"])
        assert results == [
            {
                "order": "A PAR - BUR",
                "ok": True,
                "reason": None,
                "superseded_by": "A PAR H",
                "note": "replaced by a later order in this submission: A PAR H",
                "notes": [],
            },
            {"order": "A PAR H", "ok": True, "reason": None, "stored": "A PAR H", "notes": []},
        ]
        assert service.pending_orders_view(gid)["FRANCE"] == ["A PAR H"]

    def test_the_same_order_twice_is_counted_once_not_replaced(self, service):
        gid = _new_game(service)
        results = service.submit_orders(gid, "FRANCE", ["A PAR - BUR", "A PAR - BUR"])
        assert results[0] == {
            "order": "A PAR - BUR",
            "ok": True,
            "reason": None,
            "superseded_by": "A PAR - BUR",
            "note": "listed twice in this submission; counted once",
            "notes": [],
        }
        assert service.pending_orders_view(gid)["FRANCE"] == ["A PAR - BUR"]

    def test_the_later_build_stands(self, service):
        gid = _new_game(service)
        state = GameState(
            1901, Season.WINTER, PhaseType.ADJUSTMENT,
            units=frozenset({Unit(UnitKind.ARMY, "FRANCE", Location("BUR"))}),
            ownership={"BRE": "FRANCE", "BUR": "FRANCE"},
        )
        service.restore_snapshot(gid, state_to_dict(state), phase_code="W1901A")
        results = service.submit_orders(gid, "FRANCE", ["BUILD A BRE", "BUILD F BRE"])
        assert [(r["ok"], r.get("superseded_by")) for r in results] == [(True, "BUILD F BRE"), (True, None)]
        resolution = service.process_turn(gid)["resolution"]["results"]
        assert [(r["order_str"], r["result"]) for r in resolution] == [("BUILD F BRE", "BUILD")]


class TestConvoyOrdersSurviveStorage:
    """``F ION C A ALB - APU`` with an Austrian *fleet* in ALB validated, was
    stored with the board's letters as ``F ION C F ALB - APU``, and the re-parse
    in ``submit_orders`` raised: HTTP 500, and the rest of the batch was lost."""

    def _board(self, service: GameService, *units: Unit) -> str:
        gid = _new_game(service)
        state = GameState(1901, Season.SPRING, PhaseType.MOVEMENT, units=frozenset(units), ownership={})
        service.restore_snapshot(gid, state_to_dict(state), phase_code=state.phase_name)
        return gid

    def test_a_convoy_of_a_fleet_is_one_refused_order(self, service):
        gid = self._board(
            service,
            Unit(UnitKind.FLEET, "ITALY", Location("ION")),
            Unit(UnitKind.ARMY, "ITALY", Location("ROM")),
            Unit(UnitKind.FLEET, "AUSTRIA", Location("ALB")),
        )
        results = service.submit_orders(gid, "ITALY", ["F ION C A ALB - APU", "A ROM - TUS"])
        assert results == [
            {"order": "F ION C A ALB - APU", "ok": False,
             "reason": "the unit at ALB is a fleet; only an army can be convoyed",
             "notes": [{"kind": "impossible", "code": "convoy_of_fleet",
                        "text": "Austria's F ALB is a fleet: only an army can be convoyed"}]},
            {"order": "A ROM - TUS", "ok": True, "reason": None, "stored": "A ROM - TUS", "notes": []},
        ]
        assert service.pending_orders_view(gid)["ITALY"] == ["A ROM - TUS"]

    def test_an_order_whose_stored_form_does_not_parse_is_refused(self, service, monkeypatch):
        """Belt and braces: whatever validation lets through, a stored string
        that will not parse back is refused here, not raised later."""
        gid = self._board(
            service,
            Unit(UnitKind.FLEET, "ITALY", Location("ION")),
            Unit(UnitKind.FLEET, "AUSTRIA", Location("ALB")),
        )
        monkeypatch.setattr("server.game_service.validate", lambda *_a: ValidationResult(True))
        [result] = service.submit_orders(gid, "ITALY", ["F ION C A ALB - APU"])
        assert result == {
            "order": "F ION C A ALB - APU", "ok": False,
            "reason": "parse error: malformed convoy order (must carry an army): 'F ION C F ALB - APU'",
            # The helper validates for itself, so it still explains the real problem.
            "notes": [{"kind": "impossible", "code": "convoy_of_fleet",
                       "text": "Austria's F ALB is a fleet: only an army can be convoyed"}],
        }
        assert service.pending_orders_view(gid).get("ITALY", []) == []

    def test_a_convoyed_move_without_via_is_carried(self, service):
        """The rulebook's ``A Nwy-Yor``: no VIA, still a convoyed move."""
        gid = self._board(
            service,
            Unit(UnitKind.ARMY, "ENGLAND", Location("NWY")),
            Unit(UnitKind.FLEET, "ENGLAND", Location("NTH")),
        )
        results = service.submit_orders(gid, "ENGLAND", ["A NWY - YOR", "F NTH C A NWY - YOR"])
        assert [r["ok"] for r in results] == [True, True]
        # Stored in the canonical convoyed form, which the map overlay and DAIDE read.
        assert service.pending_orders_view(gid)["ENGLAND"] == ["A NWY - YOR VIA", "F NTH C A NWY - YOR"]
        resolution = service.process_turn(gid)["resolution"]["results"]
        assert sorted((r["order_str"], r["result"]) for r in resolution) == [
            ("A NWY - YOR VIA", "OK"), ("F NTH C A NWY - YOR", "OK"),
        ]
        assert {"kind": "A", "power": "ENGLAND", "location": "YOR"} in service.view(gid)["units"]
