"""EP6/EP7: every order-walk reply carries next-step buttons, and server text sent
with parse_mode='Markdown' is escaped."""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from server.telegram_bot import orders as bot_orders
from tests.reliability_helpers import delivered, queued, rejected

pytestmark = pytest.mark.unit

GAME = [("🎮 Game menu", "g|1|hub"), ("📝 Enter orders", "g|1|all")]
WALK: dict[str, Any] = {"phase": "S1901M", "power": "FRANCE", "steps": ["A PAR"], "chosen": {"A PAR": "A PAR H"}}


def _submit(walk: Any, post: Any = None, phase: str = "S1901M") -> tuple[str, list[tuple[str, str]]]:
    sent: list[tuple[str, Any]] = []

    async def send(text: str, reply_markup: Any = None) -> None:
        sent.append((text, reply_markup))

    with patch.object(bot_orders, "active_walk", return_value=walk), \
            patch.object(bot_orders, "_end_walk"), \
            patch.object(bot_orders, "api_get", return_value={"phase": phase}), \
            patch.object(bot_orders, "unordered_note", return_value=""), \
            patch.object(bot_orders, "api_post_reliable", return_value=post):
        asyncio.run(bot_orders.submit_order_walk(send, None, 5, "7", "1"))
    text, kb = sent[0]
    return text, [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]


def test_nothing_to_submit_offers_the_way_on() -> None:
    text, buttons = _submit(None)
    assert text == "⚠️ Nothing to submit. Start again with /orderall."
    assert buttons == GAME


def test_moved_on_offers_the_way_on() -> None:
    text, buttons = _submit(dict(WALK), phase="F1901M")
    assert text.startswith("⏰ Game 1 moved on to ")
    assert buttons == GAME


def test_queued_offers_the_way_on() -> None:
    text, buttons = _submit(dict(WALK), queued(description="orders for game 1"))
    assert text.startswith("📮 The game server is unreachable right now, so I have queued your orders for game 1")
    assert buttons == GAME


def test_rejected_escapes_the_server_error_and_offers_the_way_on() -> None:
    text, buttons = _submit(dict(WALK), rejected(error="bad_order *x* a_b"))
    assert text == "❌ Error submitting orders: bad\\_order \\*x\\* a\\_b"
    assert buttons == GAME


def test_clearing_rejected_escapes_and_offers_the_way_on() -> None:
    walk = {**WALK, "chosen": {}, "replace": True, "prior": ["BUILD A PAR"]}
    text, buttons = _submit(walk, rejected(error="no_clear"))
    assert text == "❌ Error clearing orders: no\\_clear"
    assert buttons == GAME


def test_result_errors_are_escaped() -> None:
    results = [{"success": False, "order": "A PAR - BUR", "error": "bad_thing *here*"}]
    text, buttons = _submit(dict(WALK), delivered(response={"results": results}))
    assert "Error: bad\\_thing \\*here\\*" in text
    assert text.startswith("Orders received:")
    assert buttons == [("📋 My orders", "g|1|view"), ("🎮 Game menu", "g|1|hub")]


def test_single_order_rejected_and_queued_offer_next_steps() -> None:
    for outcome in (rejected(error="nope"), queued(description="orders for game 1")):
        query = Mock()
        query.from_user = Mock(id=5)
        query.edit_message_text = AsyncMock()
        with patch.object(bot_orders, "resolve_game_and_power", return_value=("1", "FRANCE")), \
                patch.object(bot_orders, "api_post_reliable", return_value=outcome):
            asyncio.run(bot_orders.submit_interactive_order(query, "1", "A PAR H", "S1901M"))
        kb = query.edit_message_text.call_args.kwargs["reply_markup"]
        assert [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row] == [
            ("🎯 Another unit", "g|1|one"), ("📋 My orders", "g|1|view"), ("🎮 Game menu", "g|1|hub")]
