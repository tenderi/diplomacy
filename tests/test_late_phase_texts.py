"""Track EB: three small text defects found in a play-through."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

from server.api import shared as api_shared
from server.telegram_bot import orders as bot_orders
from server.telegram_bot.games import deadline
from server.telegram_bot.utils import phase_label

pytestmark = pytest.mark.unit


def test_winter_phase_is_adjustments_everywhere() -> None:
    assert phase_label("W1901A") == "Winter 1901 adjustments"
    assert api_shared.phase_label("W1901A") == "Winter 1901 adjustments"


def _owed(data: dict) -> str:
    with patch.object(bot_orders, "resolve_game_and_power", return_value=("1", "GERMANY")), \
         patch.object(bot_orders, "api_get", return_value=data):
        return bot_orders._owed_text("1", "5")


def test_owed_text_ignores_a_unit_with_no_retreat() -> None:
    data = {
        "phase_type": "RETREAT",
        "units": [{"kind": "A", "location": "MUN"}],
        "orders_by_unit": {"A MUN": ["A MUN D"]},
    }
    assert _owed(data) == "GERMANY has nothing to order this phase."


def test_owed_text_counts_a_unit_that_can_retreat() -> None:
    data = {
        "phase_type": "RETREAT",
        "units": [{"kind": "A", "location": "MUN"}, {"kind": "A", "location": "BER"}],
        "orders_by_unit": {"A MUN": ["A MUN D"], "A BER": ["A BER R SIL", "A BER D"]},
    }
    assert _owed(data) == "GERMANY owes retreats for 1 unit."


_PROPOSAL = {
    "proposed_by": "GERMANY", "value_hours": 6.0, "yes_votes": ["GERMANY"],
    "no_votes": [], "needed_for_majority": 2, "vote_deadline": None,
}


def _run_deadline(power: str, proposal: dict) -> Mock:
    update, context = Mock(), Mock()
    context.args = ["1"]
    update.effective_user.id = 12345
    update.message.reply_text = AsyncMock()
    with patch("server.telegram_bot.game_context.api_get",
               return_value={"games": [{"game_id": "1", "power": power}]}), \
         patch("server.telegram_bot.games.api_get",
               return_value={"status": "ok", "deadline": None, "pending_proposal": proposal}):
        asyncio.run(deadline(update, context))
    return update.message.reply_text.call_args


def test_deadline_view_attaches_vote_buttons_for_a_power_that_has_not_voted() -> None:
    call = _run_deadline("FRANCE", _PROPOSAL)
    assert "Vote with the buttons below" in call.args[0]
    rows = call.kwargs["reply_markup"].inline_keyboard
    assert [b.callback_data for b in rows[0]] == ["g|1|dlv|yes", "g|1|dlv|no"]


def test_deadline_view_tells_a_voter_their_vote_and_has_no_buttons() -> None:
    call = _run_deadline("GERMANY", _PROPOSAL)
    assert "You voted yes." in call.args[0]
    assert "Vote with the buttons" not in call.args[0]
    assert call.kwargs["reply_markup"] is None


def test_map_legend_title_says_adjustments() -> None:
    from rendering.legend import phase_title

    assert phase_title({"season": "WINTER", "year": 1901, "phase": "ADJUSTMENT"}).startswith(
        "Winter 1901 adjustments"
    )
