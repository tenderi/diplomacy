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
