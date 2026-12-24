"""Track ES1-ES4: typed order entry in the bot (and the API's text-order path)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from engine.game import Game
from server.game_service import GameService
from server.telegram_bot import orders as bot_orders

pytestmark = pytest.mark.unit


def _service() -> tuple[GameService, Game]:
    game = Game.new_standard()
    return GameService(None, game.map), game


def test_a_multiline_order_string_is_split_by_the_api() -> None:
    service, game = _service()
    results, accepted, _ = service._check_orders(game.state, "GERMANY", ["A MUN - BUR\nA BER H; F KIE H"])
    assert [r["order"] for r in results] == ["A MUN - BUR", "A BER H", "F KIE H"]
    assert accepted == ["A MUN - BUR", "A BER H", "F KIE H"]


def test_a_support_keeps_the_kind_typed_when_no_unit_stands_there() -> None:
    service, game = _service()
    # The fleet has left KIE: only the player's own words say what was supported.
    units = tuple(u for u in game.state.units if u.province != "KIE")
    state = replace(game.state, units=units)
    results, _, _ = service._check_orders(state, "GERMANY", ["A BER S F KIE"])
    assert results[0]["stored"] == "A BER S F KIE"
    # With a unit on the board, the board decides.
    results, _, _ = service._check_orders(game.state, "GERMANY", ["A MUN S F BER"])
    assert results[0]["stored"] == "A MUN S A BER"


def _run(text: str, response: dict) -> tuple[Mock, str]:
    update, context, message = Mock(), Mock(), Mock()
    message.reply_text = AsyncMock()
    message.text = text
    update.effective_user = Mock(id=5)
    update.message = message
    context.args = text.split()[1:]
    outcome = Mock(status="delivered", response=response)
    with patch.object(bot_orders, "resolve_game_and_power", return_value=("7", "GERMANY")), \
         patch.object(bot_orders, "api_post_reliable", return_value=outcome) as post, \
         patch.object(bot_orders, "unordered_note", return_value=""):
        asyncio.run(bot_orders.order(update, context))
    return post, message.reply_text.call_args[0][0]


_OK = {"success": True, "order": "A MUN - BUR"}


def test_orders_pasted_one_per_line_are_sent_separately() -> None:
    post, _ = _run("/orders A MUN - BUR\nA BER H\n F KIE H; F DEN H", {"results": [_OK]})
    assert post.call_args[0][1]["orders"] == ["A MUN - BUR", "A BER H", "F KIE H", "F DEN H"]


def test_a_game_id_before_pasted_lines_is_still_read() -> None:
    post, _ = _run("/orders 7 A MUN - BUR\nA BER H", {"results": [_OK]})
    assert post.call_args[0][1]["orders"] == ["A MUN - BUR", "A BER H"]


def test_the_typed_reply_says_when_it_completed_the_turn() -> None:
    _, text = _run("/orders A MUN - BUR", {"results": [_OK], "auto_processed": True})
    assert text.endswith("⚡ That completed the turn -- it has been processed.")
    _, text = _run("/orders A MUN - BUR", {"results": [_OK]})
    assert "completed the turn" not in text
