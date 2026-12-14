"""Track EM: a reply the player cannot act on (an expired menu, a cancelled walk)
carries a keyboard, and the walk summary can step back."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import asyncio
import pytest
import requests

from server.telegram_bot import hub
from server.telegram_bot import orders as bot_orders
from server.telegram_bot.game_context import GameContextError
from tests.test_order_all_flow import Chat, api  # noqa: F401

pytestmark = pytest.mark.unit

GAME = [("🎮 Game menu", "g|1|hub"), ("📝 Enter orders", "g|1|all")]


def _press_data(chat: Chat, data: str) -> None:
    chat.buttons = [("x", data)]
    chat.press("x")


@pytest.mark.parametrize("data", [
    "ord|1|9|0",          # a menu that no longer exists (a restart wiped user_data)
    "ord|1|3",            # the pre-named-menu format
    "cancelunit|1",
    "ptcancel|1",
    "wlk|1|step",         # a walk the bot no longer remembers
    "wlk|1|submit",
])
def test_expired_or_cancelled_replies_offer_the_game_menu_and_orders(api, data) -> None:  # noqa: F811
    chat = Chat()
    _press_data(chat, data)
    assert chat.buttons == GAME


def test_cancelling_a_live_walk_offers_the_way_on(api) -> None:  # noqa: F811
    chat = Chat()
    chat.command([])
    chat.press("Cancel")
    assert "Order entry cancelled" in chat.text
    assert chat.buttons == GAME


def test_without_a_game_the_keyboard_is_my_games() -> None:
    kb = bot_orders.next_step_keyboard()
    assert [[(b.text, b.callback_data) for b in row] for row in kb.inline_keyboard] == [[("🎮 My games", "my_games")]]


def _hub_press(error: Exception) -> list[tuple[str, str]]:
    sent: list[Any] = []
    query = Mock()
    query.message.text = "menu"
    query.from_user = Mock(id=555)
    query.edit_message_text = AsyncMock(side_effect=lambda text, reply_markup=None, **_k: sent.append(reply_markup))
    with patch.object(hub, "resolve_game_and_power", side_effect=error):
        asyncio.run(hub.handle_game_callback(query, Mock(user_data={}), "g|7|hub"))
    return [(b.text, b.callback_data) for row in sent[0].inline_keyboard for b in row]


def test_hub_player_not_in_the_game_gets_my_games() -> None:
    assert _hub_press(GameContextError("You are not in game 7.")) == [("🎮 My games", "my_games")]


def test_hub_load_failure_gets_the_game_menu_and_orders() -> None:
    assert _hub_press(requests.ConnectionError("down")) == [
        ("🎮 Game menu", "g|7|hub"), ("📝 Enter orders", "g|7|all"),
    ]


def test_summary_has_back_and_it_lands_on_the_last_step(api) -> None:  # noqa: F811
    chat = Chat()
    chat.command([])
    chat.press("- KIE")
    chat.press("Skip")
    chat.press("Skip")
    assert "Your orders for game 1" in chat.text
    assert ("⬅️ Back", "wlk|1|back") in chat.buttons
    chat.press("Back")
    assert "Unit 3/3" in chat.text and "A MUN" in chat.text
    assert ("⏭ Skip", "wlk|1|skip") in chat.buttons


def test_retreat_sentence_uses_readable_names(monkeypatch) -> None:
    monkeypatch.setattr(bot_orders, "province_names", lambda: {"BUR": "Burgundy", "GAS": "Gascony", "BUL": "Bulgaria"})
    data = {"orders_by_unit": {"F BUL/EC": ["D F BUL/EC", "F BUL/EC R BUR"], "A MAR": ["A MAR R BUR", "A MAR R GAS"]}}
    assert bot_orders.retreat_context(data, "A MAR") == (
        "Your A MAR was dislodged: retreat to Burgundy (BUR) or Gascony (GAS), or disband. With no order it is disbanded."
    )
    assert "retreat to Burgundy (BUR)," in bot_orders.retreat_context(data, "F BUL/EC")
