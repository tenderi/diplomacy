"""Track EZ: group and Telegram post defects found in a play-through."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from telegram.error import ChatMigrated

from server._api_module import app
from server.api import shared as api_shared
from server.telegram_bot import notifications
from server.telegram_bot.games import seat_lines
from tests.bot_client import BotTestClient
from tests.reliability_helpers import OutboxProbe
from tests.test_channel_notification_level import BOT, GROUP, _group_posts, _linked_game
from tests.test_quit_and_replace import _as


@pytest.fixture
def client() -> TestClient:
    return BotTestClient(app)


@pytest.mark.unit
def test_a_migrated_group_is_resent_to_its_new_id_and_never_blocks_the_queue() -> None:
    page = {"items": [
        {"id": 1, "telegram_id": "-100", "message": "to the group", "kind": "channel_text"},
        {"id": 2, "telegram_id": "102", "message": "a DM"},
    ]}
    bot = MagicMock()

    async def send(chat_id: int, text: str, **_: object) -> None:
        if chat_id == -100:
            raise ChatMigrated(-1001)

    bot.send_message = AsyncMock(side_effect=send)
    with patch.object(notifications, "api_get", return_value=page), \
         patch.object(notifications, "api_post", return_value={}) as ack:
        assert asyncio.run(notifications.deliver_pending_notifications(bot)) == (2, 0)
    assert [c.kwargs["chat_id"] for c in bot.send_message.await_args_list] == [-100, -1001, 102]
    ack.assert_called_once_with("/bot/outbox/ack", {"delivered": [1, 2], "failed": {}})


@pytest.mark.unit
def test_seat_lines_mark_an_eliminated_power_out() -> None:
    lines = seat_lines([{"power": "TURKEY", "seated": True, "is_active": True, "out": False,
                         "eliminated": True, "nickname": "Gus"}], [])
    assert "🏳️ *TURKEY* - out (conceded or eliminated)" in lines
    assert "✅ *TURKEY* - Gus" not in lines


def test_a_game_ending_post_has_an_ending_header_and_no_orders_button(client: TestClient) -> None:
    game_id, _ = _linked_game(client, "all")
    with OutboxProbe() as probe:
        api_shared._post_turn_to_channel(game_id, "RUSSIA has won.", game_ended=True)
    rows = [r for r in probe.rows() if str(r["telegram_id"]) == GROUP]
    assert [r["message"] for r in rows] == [f"🏆 Game {game_id} has ended\nRUSSIA has won."]
    assert not (rows[0].get("payload") or {}).get("dm_start")


def test_level_none_posts_no_maps_either(client: TestClient) -> None:
    game_id, _ = _linked_game(client, "none")
    with OutboxProbe() as probe:
        api_shared._post_turn_to_channel(game_id, "Spring moved.", 0, "S1901M")
    assert _group_posts(probe) == []


@pytest.mark.parametrize(
    ("auto", "expected"),
    [
        (False, "has been removed; the turn will be processed by hand."),
        (True, "has been removed; auto-process is on, so the turn is processed as soon as every power has ordered."),
    ],
)
def test_removing_a_deadline_is_worded_for_the_game_s_processing(client: TestClient, auto: bool, expected: str) -> None:
    game_id, creator = _linked_game(client, "all")
    if auto:
        resp = client.post(f"/games/{game_id}/auto_process", json=_as(creator, enabled=True), headers=BOT)
        assert resp.status_code == 200, resp.text
    with OutboxProbe() as probe:
        resp = client.post(f"/games/{game_id}/deadline", json=_as(creator, deadline=None), headers=BOT)
        assert resp.status_code == 200, resp.text
    assert _group_posts(probe) == [f"⏰ The deadline for game {game_id} {expected}"]
