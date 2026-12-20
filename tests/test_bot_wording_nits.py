"""Wording nits from a Telegram play-through: seat labels, the hub's order lines,
/quit and /replace errors, demo examples and move-button names."""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
import requests

from server.telegram_bot import games as bot_games
from server.telegram_bot import orders as bot_orders
from server.telegram_bot.help_text import DEMO_EXAMPLE_ORDERS

pytestmark = pytest.mark.unit


def test_demo_dummies_are_computer_and_other_dummies_civil_disorder() -> None:
    seats: list[Any] = []
    assert "🤖 *AUSTRIA* - computer" in bot_games.seat_lines(seats, ["AUSTRIA"], True)
    assert "🤖 *AUSTRIA* - civil disorder" in bot_games.seat_lines(seats, ["AUSTRIA"], False)


def _http_error(detail: str) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = 400
    response._content = f'{{"detail": "{detail}"}}'.encode()
    return requests.HTTPError(detail, response=response)


@pytest.mark.parametrize(("detail", "expected"), [
    ("Player not found in game", "You are not in Game 7."),
    ("You are not authorized to quit this power.", "That power is not yours in Game 7."),
    ("Game 7 is already over; there is no seat to quit.", "Quit error: Game 7 is already over; there is no seat to quit."),
])
def test_quit_errors_are_player_ready(detail: str, expected: str) -> None:
    assert bot_games._seat_error_text("quit", "7", _http_error(detail)) == expected


@pytest.mark.parametrize(("detail", "expected"), [
    ("Power is already assigned to a user. Only unassigned, inactive powers can be replaced.",
     "FRANCE is held by a player; only a vacant seat can be taken over."),
    ("Power is not inactive and cannot be replaced. Only inactive/vacated powers can be replaced.",
     "FRANCE is not vacant; only a seat whose player has left can be taken over."),
    ("User is already in the game", "You already have a seat in Game 7."),
    ("Power not found in game", "Game 7 has no such power."),
    ("Something new", "Replace error: Something new"),
])
def test_replace_errors_are_player_ready(detail: str, expected: str) -> None:
    assert bot_games._seat_error_text("replace", "7", _http_error(detail), "FRANCE") == expected


def test_non_numeric_game_id_is_explained() -> None:
    assert bot_games._seat_error_text("quit", "abc", ValueError("invalid literal")) == (
        "Game ids are numbers, like /quit 7. You wrote 'abc'."
    )


def test_hub_lists_a_partial_power_only_under_only_some_units_ordered() -> None:
    def fake_get(path: str, **_kw: Any) -> Any:
        if path.endswith("/orders_status"):
            return {"phase": "S1901M", "submitted": ["FRANCE", "ITALY"], "missing": ["TURKEY"],
                    "incomplete": ["ITALY"]}
        if path.endswith("/state"):
            return {"phase": "S1901M", "status": "ACTIVE", "players": {}, "units_by_power": {}}
        return {}

    update, context, message = Mock(), Mock(), Mock()
    message.reply_text = AsyncMock()
    update.effective_user = Mock(id=1)
    update.message = message
    context.args = ["7"]
    with patch("server.telegram_bot.games.api_get", side_effect=fake_get), \
         patch("server.telegram_bot.game_context.api_get",
               return_value={"games": [{"game_id": "7", "power": "FRANCE"}]}):
        asyncio.run(bot_games.status(update, context))
    text = message.reply_text.call_args[0][0]
    assert "✅ *Submitted:* FRANCE\n" in text
    assert "✏️ *Only some units ordered:* ITALY\n" in text


def test_demo_examples_are_legal_orders_on_the_opening_board() -> None:
    import re

    from engine.map_loader import load_standard_map
    from engine.orders.parser import parse_order
    from engine.orders.validation import validate
    from server.game_service import _initial_state

    map_data = load_standard_map()
    state = _initial_state(map_data)
    examples = re.findall(r"`([^`]+)`", DEMO_EXAMPLE_ORDERS)
    assert examples == ["A BER - SIL", "A MUN - RUH", "F KIE - DEN", "A BER H", "A MUN S A BER - SIL"]
    for text in examples:
        result = validate(parse_order(text, power="GERMANY", map=map_data), state, map_data)
        assert result.ok, f"{text}: {result.reason}"


def test_move_button_names_the_destination_like_a_retreat() -> None:
    bot_orders._reset_province_names_cache()
    try:
        bot_orders._PROVINCE_NAMES.update({"SER": "Serbia", "BEL": "Belgium", "SPA": "Spain"})
        bot_orders._PROVINCE_NAMES_FETCHED = True
        assert bot_orders._order_label("A BUD - SER") == "➡️ Move to Serbia (SER)"
        assert bot_orders._order_label("A LON - BEL VIA") == "➡️ Move to Belgium (BEL) (by convoy)"
        assert bot_orders._order_label("F MAO - SPA/SC") == "➡️ Move to Spain (SPA/SC)"
        assert bot_orders._order_label("A BUD H") == "🛑 A BUD H"
    finally:
        bot_orders._reset_province_names_cache()
