"""EF1: ``expected_phase_code`` pins an order write to the phase it was composed for.

After a deadline processed Spring, France's Spring picks posted without a pin
were stored as Fall orders. With the pin the write is refused (409,
``X-Error-Code: phase_moved``) and nothing is stored -- also when the turn is
processed *during* the request, which only a check on the locked row catches.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from persistence.game_repo import StaleGameError
from server._api_module import app
from server.api import shared as api_shared
from tests.bot_client import BotTestClient
from tests.conftest import _get_db_url
from tests.test_client_timestamp import SECRET, _seed

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured"),
]

SPRING = ["A PAR - BUR", "A MAR H", "F BRE H"]
MOVED = (
    "The game has moved on to Fall 1901 movement; these orders were for Spring 1901 movement "
    "and were not saved. Check the new board and submit again."
)


def _set_orders(client: BotTestClient, game_id: str, fr: str, **extra: Any):
    body = {"game_id": game_id, "power": "FRANCE", "orders": SPRING, "telegram_id": fr, "bot_secret": SECRET, **extra}
    return client.post("/games/set_orders", json=body)


def _pending(game_id: str) -> dict[str, list[str]]:
    return api_shared.game_service._repo.get_pending_orders(game_id)


def _processed_to_fall(client: BotTestClient) -> tuple[str, str]:
    game_id, fr, _de, headers = _seed(client)
    assert client.post(f"/games/{game_id}/process_turn", headers=headers).status_code == 200
    assert api_shared.game_service.view(game_id)["phase"] == "F1901M"
    return game_id, fr


def test_a_stale_pin_is_refused_and_stores_nothing():
    client = BotTestClient(app)
    game_id, fr = _processed_to_fall(client)
    r = _set_orders(client, game_id, fr, expected_phase_code="S1901M")
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == MOVED
    assert r.headers["X-Error-Code"] == "phase_moved"
    assert "FRANCE" not in _pending(game_id)


def test_the_current_pin_is_accepted():
    client = BotTestClient(app)
    game_id, fr = _processed_to_fall(client)
    r = _set_orders(client, game_id, fr, expected_phase_code="F1901M")
    assert r.status_code == 200, r.text
    assert _pending(game_id)["FRANCE"] == ["A PAR - BUR", "A MAR H", "F BRE H"]


def test_no_pin_keeps_the_old_behaviour():
    client = BotTestClient(app)
    game_id, fr = _processed_to_fall(client)
    r = _set_orders(client, game_id, fr)
    assert r.status_code == 200, r.text
    assert _pending(game_id)["FRANCE"] == ["A PAR - BUR", "A MAR H", "F BRE H"]


def test_a_turn_processed_during_the_request_is_caught():
    """The turn is processed right after the request's first read of the game:
    a check on that read alone, then an unpinned write, would store Spring's
    orders as Fall's."""
    client = BotTestClient(app)
    game_id, fr, _de, headers = _seed(client)
    service = api_shared.game_service
    real_load = service.load
    fired: list[bool] = []

    def load_then_process(gid: str, *args: Any, **kwargs: Any):
        game = real_load(gid, *args, **kwargs)
        if not fired and gid == game_id:
            fired.append(True)
            service.process_turn(game_id)
        return game

    with patch.object(service, "load", side_effect=load_then_process):
        r = _set_orders(client, game_id, fr, expected_phase_code="S1901M")
    assert fired == [True]
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == MOVED
    assert service.view(game_id)["phase"] == "F1901M"
    assert "FRANCE" not in _pending(game_id)


def test_the_pin_is_checked_on_the_locked_row():
    """The turn is processed after ``submit_orders`` has loaded and checked the
    board, before it writes: only the locked write's pin can refuse it."""
    client = BotTestClient(app)
    game_id, _fr, _de, _headers = _seed(client)
    service = api_shared.game_service
    real_check = service._check_orders

    def check_then_process(*args: Any, **kwargs: Any):
        result = real_check(*args, **kwargs)
        service.process_turn(game_id)
        return result

    with patch.object(service, "_check_orders", side_effect=check_then_process), pytest.raises(StaleGameError):
        service.submit_orders(game_id, "FRANCE", SPRING, expected_phase_code="S1901M")
    assert service.view(game_id)["phase"] == "F1901M"
    assert "FRANCE" not in _pending(game_id)


def test_a_stale_clear_is_refused_and_keeps_the_new_phase_orders():
    client = BotTestClient(app)
    game_id, fr = _processed_to_fall(client)
    assert _set_orders(client, game_id, fr, expected_phase_code="F1901M").status_code == 200
    r = client.post(f"/games/{game_id}/orders/FRANCE/clear",
                    json={"telegram_id": fr, "bot_secret": SECRET, "expected_phase_code": "S1901M"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "The game has moved on to Fall 1901 movement; nothing was cleared. Check the new board."
    assert _pending(game_id)["FRANCE"] == ["A PAR - BUR", "A MAR H", "F BRE H"]
    ok = client.post(f"/games/{game_id}/orders/FRANCE/clear",
                     json={"telegram_id": fr, "bot_secret": SECRET, "expected_phase_code": "F1901M"})
    assert ok.status_code == 200, ok.text
    assert "FRANCE" not in _pending(game_id)
