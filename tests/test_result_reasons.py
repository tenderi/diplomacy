"""CA4: a support void for the supporter's own unit and a convoy broken by a
dislodged fleet say so, in the turn DM's lines and in ``/last_resolution``'s
``reason``, from boards the engine really adjudicates (no database)."""
from __future__ import annotations

from typing import Any

import pytest

from engine.adjudicator.movement import adjudicate_movement
from engine.map_loader import load_standard_map
from engine.orders.parser import parse_order
from engine.types import GameState, Location, PhaseType, Season, Unit, UnitKind
from server.game_service import GameService, _decorated_results, _resolution_dict, own_unit_support_note

pytestmark = pytest.mark.unit

_MAP = load_standard_map()


def _resolve(units: dict[str, str], orders: dict[str, list[str]]) -> dict[str, Any]:
    """Adjudicate ``orders`` on a board of ``units`` ({"A VIE": "AUSTRIA"})."""
    board = frozenset(
        Unit(UnitKind(text[0]), power, Location(text[2:])) for text, power in units.items()
    )
    state = GameState(1901, Season.SPRING, PhaseType.MOVEMENT, units=board)
    parsed = [parse_order(o, power=p, map=_MAP) for p, os in orders.items() for o in os]
    resolution, _ = adjudicate_movement(_MAP, state, parsed)
    return _resolution_dict(resolution, state)


class _Repo:
    def __init__(self, resolution: dict[str, Any]) -> None:
        self._resolution = resolution

    def get_resolution_history(self, _game_id: str) -> dict[str, dict[str, Any]]:
        return {"1": self._resolution}

    def get_order_history(self, _game_id: str) -> dict[str, dict[str, list[str]]]:
        return {"1": getattr(self, "orders", {})}


def _outcomes(resolution: dict[str, Any]) -> dict[str, list[str]]:
    return GameService(_Repo(resolution)).turn_outcomes("1", 1)


def _reasons(resolution: dict[str, Any]) -> dict[str, str]:
    return {r["order_str"]: r["reason"] for r in _decorated_results(resolution) if "reason" in r}


def test_a_support_onto_the_supporters_own_unit_says_it_had_no_effect() -> None:
    res = _resolve(
        {"A VEN": "ITALY", "A VIE": "AUSTRIA", "F TRI": "AUSTRIA"},
        {"ITALY": ["A VEN - TRI"], "AUSTRIA": ["A VIE S A VEN - TRI", "F TRI H"]},
    )
    assert [r["result"] for r in res["results"] if r["order"]["type"] == "SUPPORT_MOVE"] == ["VOID"]
    assert _outcomes(res)["AUSTRIA"] == [
        "F TRI held.",
        "A VIE S A VEN - TRI had no effect: it would dislodge your own F TRI.",
    ]
    assert _reasons(res) == {"A VIE S A VEN - TRI": "it would dislodge your own F TRI"}


def test_a_support_of_a_move_that_was_not_ordered_says_the_unit_did_not_move() -> None:
    res = _resolve(
        {"A VEN": "ITALY", "A VIE": "AUSTRIA", "F TRI": "AUSTRIA"},
        {"ITALY": ["A VEN H"], "AUSTRIA": ["A VIE S A VEN - TRI", "F TRI H"]},
    )
    assert "A VIE S A VEN - TRI had no effect: A VEN did not move to TRI." in _outcomes(res)["AUSTRIA"]
    assert _reasons(res) == {"A VIE S A VEN - TRI": "A VEN did not move to TRI"}


def test_a_support_to_hold_of_a_unit_that_moved_says_it_moved() -> None:
    res = _resolve(
        {"A VEN": "ITALY", "A TYR": "AUSTRIA"},
        {"ITALY": ["A VEN - PIE"], "AUSTRIA": ["A TYR S A VEN"]},
    )
    assert _reasons(res) == {"A TYR S A VEN": "A VEN moved"}
    assert _outcomes(res)["AUSTRIA"] == ["A TYR S A VEN had no effect: A VEN moved."]


def test_a_support_to_hold_of_a_unit_whose_move_bounced_says_it_was_ordered_to_move() -> None:
    res = _resolve(
        {"A VEN": "ITALY", "A MAR": "FRANCE", "A TYR": "AUSTRIA"},
        {"ITALY": ["A VEN - PIE"], "FRANCE": ["A MAR - PIE"], "AUSTRIA": ["A TYR S A VEN"]},
    )
    assert _reasons(res) == {"A TYR S A VEN": "A VEN was ordered to move"}


def test_a_support_out_of_the_supporters_reach_stays_invalid() -> None:
    res = _resolve(
        {"A VEN": "ITALY", "A VIE": "AUSTRIA"},
        {"ITALY": ["A VEN - PIE"], "AUSTRIA": ["A VIE S A VEN - PIE"]},
    )
    assert "A VIE S A VEN - PIE was invalid, so the unit held." in _outcomes(res)["AUSTRIA"]
    assert _reasons(res) == {}


def test_a_support_of_a_unit_that_is_not_there_stays_invalid() -> None:
    res = _resolve({"A VIE": "AUSTRIA"}, {"AUSTRIA": ["A VIE S A BUD - TRI"]})
    assert "A VIE S A BUD - TRI was invalid, so the unit held." in _outcomes(res)["AUSTRIA"]
    assert _reasons(res) == {}


def test_a_convoy_broken_by_a_dislodged_fleet_names_the_fleet() -> None:
    res = _resolve(
        {"A LON": "ENGLAND", "F NTH": "ENGLAND", "F SKA": "GERMANY", "F HEL": "GERMANY"},
        {"ENGLAND": ["A LON - NWY VIA", "F NTH C A LON - NWY"], "GERMANY": ["F SKA - NTH", "F HEL S F SKA - NTH"]},
    )
    assert _outcomes(res)["ENGLAND"] == [
        "A LON - NWY VIA CONVOY failed: the convoy was broken when F NTH was dislodged.",
        "F NTH C A LON - NWY failed; dislodged by F SKA (GERMANY).",
    ]
    assert _reasons(res) == {"A LON - NWY VIA": "F NTH was dislodged"}


def test_a_surviving_fleet_of_a_broken_chain_names_the_lost_fleet() -> None:
    res = _resolve(
        {"A LON": "ENGLAND", "F ENG": "ENGLAND", "F MAO": "ENGLAND", "F BRE": "FRANCE", "F IRI": "FRANCE"},
        {
            "ENGLAND": ["A LON - POR VIA", "F ENG C A LON - POR", "F MAO C A LON - POR"],
            "FRANCE": ["F BRE - MAO", "F IRI S F BRE - MAO"],
        },
    )
    assert _reasons(res) == {
        "A LON - POR VIA": "F MAO was dislodged",
        "F ENG C A LON - POR": "F MAO was dislodged",
    }


def test_a_dislodged_fleet_off_the_route_is_not_blamed() -> None:
    # F MAO cannot carry A LON to NWY: its convoy is VOID, and its dislodgement
    # did not break anything.
    res = _resolve(
        {"A LON": "ENGLAND", "F NTH": "ENGLAND", "F MAO": "ENGLAND", "F BRE": "FRANCE", "F GAS": "FRANCE"},
        {
            "ENGLAND": ["A LON - NWY VIA", "F MAO C A LON - NWY", "F NTH H"],
            "FRANCE": ["F BRE - MAO", "F GAS S F BRE - MAO"],
        },
    )
    assert "A LON - NWY VIA CONVOY failed: no convoy route." in _outcomes(res)["ENGLAND"]
    assert _reasons(res) == {}


def test_a_convoy_with_no_fleet_ordered_keeps_no_convoy_route() -> None:
    res = _resolve({"A LON": "ENGLAND", "F NTH": "ENGLAND"}, {"ENGLAND": ["A LON - NWY VIA", "F NTH H"]})
    assert "A LON - NWY VIA CONVOY failed: no convoy route." in _outcomes(res)["ENGLAND"]
    assert _reasons(res) == {}


def test_a_foreign_convoy_of_an_army_that_walked_says_it_moved_by_land() -> None:
    # Repro A: A HOL walks to BEL (no VIA, only English convoys); F NTH's
    # dislodgement broke nothing, so no "convoy was broken" for F HEL.
    res = _resolve(
        {"A HOL": "GERMANY", "F HEL": "ENGLAND", "F NTH": "ENGLAND", "F ENG": "FRANCE", "F LON": "FRANCE"},
        {
            "GERMANY": ["A HOL - BEL"],
            "ENGLAND": ["F HEL C A HOL - BEL", "F NTH C A HOL - BEL"],
            "FRANCE": ["F ENG - NTH", "F LON S F ENG - NTH"],
        },
    )
    walked = "A HOL moved to BEL by land, so the convoy was not used"
    assert _reasons(res) == {"F HEL C A HOL - BEL": walked, "F NTH C A HOL - BEL": walked}
    assert _outcomes(res)["ENGLAND"] == [
        f"F HEL C A HOL - BEL had no effect: {walked}.",
        f"F NTH C A HOL - BEL had no effect: {walked}; dislodged by F ENG (FRANCE).",
    ]


def test_a_foreign_convoy_of_an_army_that_walked_and_bounced_says_it_tried() -> None:
    res = _resolve(
        {"A PIC": "FRANCE", "F ENG": "ENGLAND", "A BEL": "GERMANY"},
        {"FRANCE": ["A PIC - BEL"], "ENGLAND": ["F ENG C A PIC - BEL"], "GERMANY": ["A BEL H"]},
    )
    assert _reasons(res)["F ENG C A PIC - BEL"] == "A PIC tried to move to BEL by land, so the convoy was not used"


@pytest.mark.parametrize(
    ("army_order", "reason"),
    [
        ("A LON H", "A LON held"),
        ("A LON - WAL", "A LON moved to WAL instead"),
        ("A LON S A YOR", "A LON did not move to BEL"),
    ],
)
def test_a_legal_convoy_whose_army_did_not_go_says_what_the_army_did(army_order: str, reason: str) -> None:
    res = _resolve(
        {"A LON": "ENGLAND", "A YOR": "ENGLAND", "F NTH": "ENGLAND"},
        {"ENGLAND": [army_order, "A YOR H", "F NTH C A LON - BEL"]},
    )
    assert _reasons(res) == {"F NTH C A LON - BEL": reason}
    assert f"F NTH C A LON - BEL had no effect: {reason}." in _outcomes(res)["ENGLAND"]


def test_a_convoy_whose_army_bounced_elsewhere_says_it_tried() -> None:
    res = _resolve(
        {"A LON": "ENGLAND", "F NTH": "ENGLAND", "A WAL": "FRANCE"},
        {"ENGLAND": ["A LON - WAL", "F NTH C A LON - BEL"], "FRANCE": ["A WAL H"]},
    )
    assert _reasons(res) == {"F NTH C A LON - BEL": "A LON tried to move to WAL instead"}


@pytest.mark.parametrize(
    ("units", "orders", "line"),
    [
        # No unit at the origin.
        ({"F NTH": "ENGLAND"}, ["F NTH C A LON - BEL"], "F NTH C A LON - BEL"),
        # The unit at the origin is a fleet.
        ({"F LON": "ENGLAND", "F NTH": "ENGLAND"}, ["F LON H", "F NTH C A LON - BEL"], "F NTH C F LON - BEL"),
        # F MAO is on no route from LON to BEL.
        ({"A LON": "ENGLAND", "F MAO": "ENGLAND"}, ["A LON H", "F MAO C A LON - BEL"], "F MAO C A LON - BEL"),
    ],
)
def test_a_genuinely_invalid_convoy_stays_invalid(units: dict[str, str], orders: list[str], line: str) -> None:
    res = _resolve(units, {"ENGLAND": orders})
    assert _reasons(res) == {}
    assert f"{line} was invalid, so the unit held." in _outcomes(res)["ENGLAND"]


def test_own_unit_support_note_names_the_unit() -> None:
    assert own_unit_support_note("F", Location("TRI")) == (
        "your own F TRI is there: this support has no effect unless it moves away"
    )
