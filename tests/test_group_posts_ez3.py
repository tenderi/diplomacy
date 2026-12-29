"""Track EZ, third part: a migrated group's link follows it (EZ1b), and seat
changes are announced to the group (EZ8)."""
from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from fastapi.testclient import TestClient
from telegram.error import ChatMigrated

from server._api_module import app
from server.api.shared import ADMIN_TOKEN, db_service, vacant_seat_hint
from server.telegram_bot import app as bot_app
from server.telegram_bot import notifications
from server.telegram_bot.api_client import ApiUnreachableError
from tests.bot_client import BotTestClient
from tests.reliability_helpers import OutboxProbe
from tests.test_channel_notification_level import BOT, GROUP, _group_posts, _linked_game
from tests.test_quit_and_replace import _as, _telegram_user

ADMIN = {"X-Admin-Token": ADMIN_TOKEN}


def _fresh_chat_id() -> str:
    """A chat id no earlier run of the suite linked (the test database persists)."""
    return str(-1_000_000_000_000 - uuid.uuid4().int % 10**9)


@pytest.fixture
def client() -> TestClient:
    return BotTestClient(app)


# --- EZ1b: the relink route ------------------------------------------------------

def test_migrate_moves_the_link_and_readdresses_unsent_posts(client: TestClient) -> None:
    game_id, _ = _linked_game(client, "all")
    new_id = _fresh_chat_id()
    with OutboxProbe() as probe:
        db_service.enqueue_bot_notification(GROUP, "pending", kind="channel_text")
        resp = client.post(f"/channels/{GROUP}/migrate", json={"new_chat_id": int(new_id)}, headers=BOT)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"status": "ok", "games": [game_id]}
    rows = [r for r in probe.rows() if r["message"] == "pending"]
    assert [str(r["telegram_id"]) for r in rows] == [new_id]
    assert client.get(f"/channels/{new_id}/game", headers=BOT).json()["game_id"] == game_id
    assert db_service.get_game_channel_info(game_id)["channel_id"] == new_id
    # Idempotent: the old id now has no game.
    again = client.post(f"/channels/{GROUP}/migrate", json={"new_chat_id": int(new_id)}, headers=BOT)
    assert again.json() == {"status": "ok", "games": []}


def test_migrate_is_bot_secret_only(client: TestClient) -> None:
    body = {"new_chat_id": -1005550002}
    assert client.post(f"/channels/{GROUP}/migrate", json=body).status_code == 401
    assert client.post(f"/channels/{GROUP}/migrate", json=body, headers=ADMIN).status_code == 401


def test_migrate_to_a_chat_linked_to_another_game_is_409(client: TestClient) -> None:
    game_id, _ = _linked_game(client, "all")
    other = _fresh_chat_id()
    other_game = str(client.post(
        "/games/create", json=_as(_telegram_user(client, "Other"), map_name="standard"), headers=BOT
    ).json()["game_id"])
    assert client.post(f"/games/{other_game}/channel/link", json={"channel_id": other},
                       headers={**BOT, **ADMIN}).status_code == 200
    resp = client.post(f"/channels/{GROUP}/migrate", json={"new_chat_id": int(other)}, headers=BOT)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "The new chat id is already linked to another game."
    assert db_service.get_game_channel_info(game_id)["channel_id"] == GROUP


def test_the_outbox_loop_relinks_on_chat_migrated_and_survives_a_failed_relink() -> None:
    page = {"items": [{"id": 1, "telegram_id": "-100", "message": "to the group", "kind": "channel_text"}]}
    bot = MagicMock()

    async def send(chat_id: int, text: str, **_: object) -> None:
        if chat_id == -100:
            raise ChatMigrated(-1001)

    bot.send_message = AsyncMock(side_effect=send)
    posts: list[tuple] = []

    def api_post(endpoint: str, body: dict) -> dict:
        posts.append((endpoint, body))
        if endpoint.endswith("/migrate"):
            raise ApiUnreachableError("down")
        return {}

    with patch.object(notifications, "api_get", return_value=page), \
         patch.object(notifications, "api_post", side_effect=api_post):
        assert asyncio.run(notifications.deliver_pending_notifications(bot)) == (1, 0)
    assert posts == [
        ("/channels/-100/migrate", {"new_chat_id": -1001}),
        ("/bot/outbox/ack", {"delivered": [1], "failed": {}}),
    ]


def test_relink_swallows_an_http_error() -> None:
    with patch.object(notifications, "api_post", side_effect=requests.HTTPError("409")) as post:
        notifications.relink_migrated_chat(-1, -2)  # does not raise
    post.assert_called_once_with("/channels/-1/migrate", {"new_chat_id": -2})


@pytest.mark.parametrize("to_id,from_id,chat_id,expected", [
    (-1001, None, -100, (-100, -1001)),
    (None, -100, -1001, (-100, -1001)),
])
def test_a_migration_service_message_relinks(to_id, from_id, chat_id, expected) -> None:
    message = MagicMock(migrate_to_chat_id=to_id, migrate_from_chat_id=from_id, chat_id=chat_id)
    update = MagicMock(effective_message=message)
    with patch.object(bot_app, "relink_migrated_chat") as relink:
        asyncio.run(bot_app.group_migrated(update, MagicMock()))
    relink.assert_called_once_with(*expected)


# --- EZ8: seat changes reach the group -------------------------------------------

def test_quit_replace_inactive_and_dummies_are_posted_to_the_group(client: TestClient) -> None:
    game_id, creator = _linked_game(client, "all")
    with OutboxProbe() as probe:
        assert client.post(f"/games/{game_id}/quit", json=_as(creator)).status_code == 200
    assert _group_posts(probe) == [
        f"FRANCE has left game {game_id}. {vacant_seat_hint(game_id, ['FRANCE'])} "
        "Until then its draw vote is still needed."
    ]

    taker = _telegram_user(client, "Taker")
    with OutboxProbe() as probe:
        assert client.post(f"/games/{game_id}/replace", json=_as(taker, power="FRANCE")).status_code == 200
    assert _group_posts(probe) == [f"FRANCE has taken over a vacant seat in game {game_id}."]

    with OutboxProbe() as probe:
        resp = client.post(f"/games/{game_id}/players/FRANCE/mark_inactive", headers=ADMIN)
        assert resp.status_code == 200, resp.text
    assert _group_posts(probe) == ["FRANCE has been marked inactive by admin and is eligible for replacement."]

    with OutboxProbe() as probe:
        resp = client.post(f"/games/{game_id}/dummies", json={"power": "ITALY", "dummy": True}, headers=ADMIN)
        assert resp.status_code == 200, resp.text
    assert _group_posts(probe) == [f"ITALY in game {game_id} is now played by civil disorder."]
    with OutboxProbe() as probe:
        resp = client.post(f"/games/{game_id}/dummies", json={"power": "ITALY", "dummy": False}, headers=ADMIN)
        assert resp.status_code == 200, resp.text
    assert _group_posts(probe) == [f"ITALY in game {game_id} is open again -- /join {game_id} to take it."]


def test_seat_change_posts_follow_the_notification_level(client: TestClient) -> None:
    game_id, creator = _linked_game(client, "important")
    with OutboxProbe() as probe:
        assert client.post(f"/games/{game_id}/quit", json=_as(creator)).status_code == 200
        assert client.post(f"/games/{game_id}/dummies", json={"power": "ITALY", "dummy": True},
                           headers=ADMIN).status_code == 200
    assert _group_posts(probe) == []
