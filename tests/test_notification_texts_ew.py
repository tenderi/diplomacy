"""EW4/EW5: the no-deadline nag goes to the creator alone, and the draw-vote DM
carries an "Agree to draw" button."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from server._api_module import app
from server.api import shared as api_shared
from tests.reliability_helpers import OutboxProbe
from tests.test_draw_concede_notifications import POWERS, _seeded_game
from tests.test_quit_and_replace import BOT_SECRET

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_a_vote_dm_has_an_agree_button_and_a_withdrawal_has_none() -> None:
    client = TestClient(app)
    game_id, users = _seeded_game(client)
    headers, _tg = users[0]
    with OutboxProbe() as probe:
        client.post(f"/games/{game_id}/draw_vote", json={"power": POWERS[0], "vote": True}, headers=headers)
    rows = probe.rows()
    assert len(rows) == 6
    assert {r["payload"]["buttons"][0][0]["callback_data"] for r in rows} == {f"g|{game_id}|dr|n"}
    assert rows[0]["payload"]["buttons"][0][0]["text"] == "🕊️ Agree to draw"
    with OutboxProbe() as probe:
        client.post(f"/games/{game_id}/draw_vote", json={"power": POWERS[0], "vote": False}, headers=headers)
    assert [r["payload"] for r in probe.rows()] == [None] * 6


def test_only_the_creator_is_told_how_to_set_a_deadline() -> None:
    client = TestClient(app)
    game_id, users = _seeded_game(client)
    creator_tg = users[0][1]
    row = api_shared.db_service.get_game_by_game_id(game_id)
    api_shared.db_service.update_game_deadline(int(row.id), datetime.now(timezone.utc) + timedelta(hours=1))
    with OutboxProbe() as probe:
        resp = client.post(f"/games/{game_id}/process_turn", headers={"X-Bot-Secret": BOT_SECRET})
    assert resp.status_code == 200, resp.text
    got = probe.by_recipient()
    nag = f"To set one, use /deadline {game_id} <hours>"
    assert [tg for tg, msgs in got.items() if any(nag in m for m in msgs)] == [creator_tg]
    others = [m for tg, msgs in got.items() if tg != creator_tg for m in msgs]
    assert others and all(m.endswith("\n\nNo deadline is set for Fall 1901 movement.") for m in others)
