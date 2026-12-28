"""EY1: ``GET /games/{id}/last_resolution`` names the seated powers that sent no orders."""
from __future__ import annotations

import pytest

from server._api_module import app
from tests.bot_client import BotTestClient
from tests.conftest import _get_db_url
from tests.test_quit_and_replace import BOT_SECRET
from tests.test_turn_notifications import _seeded_game

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured"),
]


def test_last_resolution_names_the_powers_that_sent_no_orders() -> None:
    client = BotTestClient(app)
    game_id, _row_id, users = _seeded_game(client)
    assert client.get(f"/games/{game_id}/last_resolution").json() == {"results": []}
    resp = client.post(
        "/games/set_orders",
        json={
            "game_id": game_id, "power": "FRANCE", "orders": ["A PAR - BUR"],
            "telegram_id": users[1][1], "bot_secret": BOT_SECRET,
        },
    )
    assert resp.status_code == 200, resp.text
    assert client.post(f"/games/{game_id}/process_turn", headers=users[0][0]).status_code == 200
    view = client.get(f"/games/{game_id}/last_resolution").json()
    assert view["unordered"] == {
        "phase_type": "M",
        "powers": ["AUSTRIA", "ENGLAND", "GERMANY", "ITALY", "RUSSIA", "TURKEY"],
    }


def _service(monkeypatch, phase: str, results: list[dict], disorder=None, waived=None):
    """A GameService whose stored turn 3 is ``results`` (no orders submitted by anyone)."""
    from server.game_service import GameService

    svc = object.__new__(GameService)
    monkeypatch.setattr(svc, "resolution_history", lambda _g: {"3": {"phase": phase, "results": results}})
    monkeypatch.setattr(svc, "order_history", lambda _g: {})
    monkeypatch.setattr(svc, "dummy_powers", lambda _g: frozenset())
    monkeypatch.setattr(svc, "civil_disorder_disbands", lambda _g, _t: disorder or {})
    monkeypatch.setattr(svc, "waived_builds", lambda _g, _t: waived or {})
    return svc


def _r(power: str, **extra):
    return {"order": {"power": power}, **extra}


def test_a_trapped_unit_is_not_a_lapse(monkeypatch) -> None:
    results = [_r("FRANCE", result="DISBAND"), _r("ITALY", result="DISBAND", civil_disorder=True)]
    svc = _service(monkeypatch, "S1901R", results)
    assert svc.unordered_powers("g", {"FRANCE", "ITALY"}) == {"phase_type": "R", "powers": ["ITALY"]}
    only_trapped = _service(monkeypatch, "S1901R", results[:1])
    assert only_trapped.unordered_powers("g", {"FRANCE"}) is None


def test_a_build_with_no_free_home_centre_is_not_a_lapse(monkeypatch) -> None:
    results = [_r("FRANCE", result="WAIVE"), _r("ITALY", result="WAIVE")]
    svc = _service(monkeypatch, "F1901A", results, waived={"ITALY": (1, False)})
    assert svc.unordered_powers("g", {"FRANCE", "ITALY"}) == {"phase_type": "A", "powers": ["ITALY"]}
    disorder = _service(monkeypatch, "F1901A", results, disorder={"FRANCE": ["A PAR"]})
    assert disorder.unordered_powers("g", {"FRANCE"}) == {"phase_type": "A", "powers": ["FRANCE"]}
    none = _service(monkeypatch, "F1901A", results[:1])
    assert none.unordered_powers("g", {"FRANCE"}) is None


def test_a_movement_turn_counts_every_unordered_power(monkeypatch) -> None:
    svc = _service(monkeypatch, "S1901M", [_r("FRANCE", result="OK"), _r("ITALY", result="OK")])
    assert svc.unordered_powers("g", {"FRANCE", "ITALY"}) == {"phase_type": "M", "powers": ["FRANCE", "ITALY"]}
