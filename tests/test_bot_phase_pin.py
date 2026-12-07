"""EF1 in the bot: every order write carries the phase the player saw.

A one-unit menu (``ord|``) tapped after the turn moved on is refused by the
server and the player is told why; a write queued while the API was down and
replayed after the turn is rejected (DM'd), not retried.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
import requests

from server.telegram_bot import api_client, notifications
from server.telegram_bot.outbox import REJECTED, reset_outbox_for_tests
from tests.test_order_all_flow import MOVEMENT, Chat, _board, _delivered, api  # noqa: F401
from tests.test_telegram_hub import _buttons, _hub_api_get, _press, two_games  # noqa: F401

pytestmark = pytest.mark.unit

MOVED = (
    "The game has moved on to Fall 1901 movement; these orders were for Spring 1901 movement "
    "and were not saved. Check the new board and submit again."
)


@pytest.fixture
def fresh_outbox(tmp_path):
    return reset_outbox_for_tests(tmp_path / "outbox.sqlite3")


def _resp(status: int, body: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.json.return_value = body
    if status >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"{status} error", response=resp)
    else:
        resp.raise_for_status.return_value = None
    return resp


def test_a_stale_one_unit_menu_is_refused_with_the_reason(fresh_outbox) -> None:
    chat = Chat()
    chat.buttons = [("go", "selunit|1|A MUN")]
    with patch("server.telegram_bot.game_context.api_get", return_value={"games": [{"game_id": "1", "power": "GERMANY"}]}), \
         patch("server.telegram_bot.orders.api_get", side_effect=_board("S1901M", MOVEMENT)):
        chat.press("go")
        # The deadline processes Spring; the player taps the Spring menu.
        with patch.object(api_client.requests, "post", return_value=_resp(409, {"detail": MOVED})) as post:
            chat.press("- RUH")
    body = post.call_args.kwargs["json"]
    assert body["orders"] == ["A MUN - RUH"]
    assert body["expected_phase_code"] == "S1901M"
    assert chat.text == f"❌ Error submitting order: {MOVED}"
    assert fresh_outbox.pending(chat_id=555) == []


def test_the_walk_submit_is_pinned_to_its_phase(api) -> None:  # noqa: F811
    chat = Chat()
    chat.command([])
    chat.press("- KIE")
    chat.press("Skip")
    chat.press("- RUH")
    chat.press("Submit 2 orders")
    assert api.post.call_args[0][1]["expected_phase_code"] == "S1901M"


def test_the_menu_clear_is_pinned_to_the_phase_it_asked_about(two_games) -> None:  # noqa: F811
    with patch("server.telegram_bot.hub.api_get", side_effect=_hub_api_get):
        query, _ = _press("g|3|clr")
    assert query.edit_message_text.call_args[0][0] == "Clear all your orders in game 3 for Spring 1901 movement?"
    assert ("🗑 Yes, clear them", "g|3|clrok|S1901M") in _buttons(query.edit_message_text.call_args[1]["reply_markup"])
    done = SimpleNamespace(status="delivered", response={}, error=None)
    # Both taps on the same confirmation, each in a fresh context (as after a
    # bot restart), stay pinned to the phase it asked about.
    for _ in range(2):
        with patch("server.telegram_bot.hub.api_post_reliable", return_value=done) as post:
            _press("g|3|clrok|S1901M")
        assert post.call_args[0] == (
            "/games/3/orders/GERMANY/clear", {"telegram_id": "555", "expected_phase_code": "S1901M"}
        )


def test_a_queued_write_replayed_after_the_turn_is_rejected_not_requeued(fresh_outbox) -> None:
    with patch.object(api_client.requests, "post", side_effect=requests.ConnectionError("down")):
        queued = api_client.api_post_reliable(
            "/games/set_orders",
            {"game_id": "1", "power": "GERMANY", "orders": ["A MUN H"], "merge": True, "expected_phase_code": "S1901M"},
            chat_id=555,
            description="orders for game 1 (GERMANY): A MUN H",
        )
    assert queued.status == "queued"
    fresh_outbox._conn.execute("UPDATE outbox SET next_attempt_at = NULL")
    bot = MagicMock()
    bot.send_message = AsyncMock()
    with patch.object(api_client.requests, "post", return_value=_resp(409, {"detail": MOVED})) as post:
        finished = asyncio.run(notifications.replay_outbox(bot))
    assert post.call_args.kwargs["json"]["expected_phase_code"] == "S1901M"
    assert [r.status for r in finished] == ["rejected"]
    assert fresh_outbox.get(queued.entry.id).state == REJECTED
    assert fresh_outbox.pending(chat_id=555) == []
    assert bot.send_message.await_args.kwargs["text"].endswith(f"The server refused it: {MOVED}")
    # Nothing is left to retry.
    with patch.object(api_client.requests, "post") as again:
        assert asyncio.run(notifications.replay_outbox(Mock(send_message=AsyncMock()))) == []
    again.assert_not_called()
