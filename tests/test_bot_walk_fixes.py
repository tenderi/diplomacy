"""Track EE: four small defects in the bot's interactive order walk."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from server.telegram_bot import orders as bot_orders
from tests.test_order_all_flow import MOVEMENT, RUSSIA_BUILDS, Chat, _board, _delivered, api  # noqa: F401

pytestmark = pytest.mark.unit

DISBAND_1 = {
    "phase": "W1901A",
    "phase_type": "ADJUSTMENT",
    "adjustment": {"delta": -1, "action": "disband", "slots": 1},
    "orders": ["D A BER", "D F KIE"],
    "orders_by_unit": {},
    "units": [],
}


def test_change_then_skip_every_slot_offers_a_submit_that_clears(api) -> None:  # noqa: F811
    api.get.side_effect = _board("W1901A", DISBAND_1, pending=["D F KIE"])
    chat = Chat()
    chat.command([])
    chat.press("Change them")
    chat.press("Skip")
    assert "Submitting with no disbands clears the ones you ordered earlier." in chat.text
    chat.press("Submit with no disbands")
    api.post.assert_called_once()
    path, body = api.post.call_args[0][:2]
    assert path == "/games/1/orders/GERMANY/clear"
    assert body == {"telegram_id": "555", "expected_phase_code": "W1901A"}
    assert "cleared" in chat.text


def test_change_walk_with_no_earlier_orders_has_no_replace_sentence(api) -> None:  # noqa: F811
    api.get.side_effect = _board("W1901A", DISBAND_1, pending=[])
    chat = Chat()
    chat.command([])
    chat.press("Skip")
    assert "Submitting replaces" not in chat.text
    assert not any("Submit" in t for t, _ in chat.buttons)


FLEET = {
    **MOVEMENT,
    "units": [{"kind": "F", "location": "KIE"}],
    "orders_by_unit": {"F KIE": ["F KIE H", "F KIE - DEN", "F KIE C A BER - DEN", "F KIE S A MUN - BER"]},
}


@pytest.mark.parametrize("opener", ["Convoy", "Support"])
def test_back_in_a_submenu_returns_to_the_unit_step(api, opener) -> None:  # noqa: F811
    api.get.side_effect = _board("S1901M", FLEET)
    chat = Chat()
    chat.command([])
    chat.press(opener)
    assert not any("Cancel" in t for t, _ in chat.buttons)
    chat.press("Back")
    assert "Unit 1/1" in chat.text and "F KIE" in chat.text
    chat.press("Cancel")  # the walk is still alive: this is the walk's own Cancel
    assert "Order entry cancelled" in chat.text


def test_submenu_outside_a_walk_still_cancels(api) -> None:  # noqa: F811
    api.get.side_effect = _board("S1901M", FLEET)
    chat = Chat()
    chat.buttons = [("go", "selunit|1|F KIE")]
    chat.press("go")
    chat.press("Convoy")
    chat.press("Cancel")
    assert chat.text == "❌ Selection cancelled for game 1."


def test_abandoned_walk_does_not_leak_into_selectunit(api) -> None:  # noqa: F811
    api.get.side_effect = _board("S1901M", FLEET)
    chat = Chat()
    chat.command([])  # /orderall, then abandoned
    update = Mock()
    update.effective_user = Mock(id=555)
    update.message = Mock()
    update.message.reply_text = AsyncMock(side_effect=chat._capture)
    chat.context.args = []
    asyncio.run(bot_orders.selectunit(update, chat.context))
    chat.press("F KIE")
    chat.press("Convoy")
    assert not any("Back" in t for t, _ in chat.buttons)
    chat.press("Cancel")
    assert chat.text == "❌ Selection cancelled for game 1."


def test_build_duty_line_follows_the_walk(api) -> None:  # noqa: F811
    api.get.side_effect = _board("W1901A", RUSSIA_BUILDS)
    chat = Chat()
    chat.command([])
    assert "free home centres: MOS, SEV, STP" in chat.text
    chat.press("Build fleet STP")
    assert "Build 2 of 2" in chat.text
    assert "free home centres: MOS, SEV)" in chat.text


def test_one_order_pick_says_a_same_site_build_replaced_the_old_one(api) -> None:  # noqa: F811
    api.get.side_effect = _board("W1901A", RUSSIA_BUILDS, pending=["BUILD A SEV"])
    api.post.return_value = _delivered({"results": [{"success": True, "order": "BUILD F SEV"}]})
    query = Mock()
    query.from_user = Mock(id=555)
    query.edit_message_text = AsyncMock()
    asyncio.run(bot_orders.submit_interactive_order(query, "1", "BUILD F SEV"))
    text = query.edit_message_text.call_args[0][0]
    assert "↩️ This replaced BUILD A SEV" in text
