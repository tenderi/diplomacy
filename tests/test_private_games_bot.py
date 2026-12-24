"""W8 in the bot: /join with a password, the private-game join menu, the lock icon.

Thin-client tests: every HTTP call is mocked (see test_deadline_command.py).
"""
from __future__ import annotations

import asyncio
from unittest.mock import DEFAULT, AsyncMock, Mock, patch

import pytest
from telegram.error import BadRequest

from server.telegram_bot import api_client
from server.telegram_bot.games import _power_selection_prompt, join, replace

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_group(monkeypatch):
    """These games belong to no Telegram group (group rules: test_telegram_groups.py)."""
    async def open_to_all(*_a, **_kw):
        return True

    monkeypatch.setattr("server.telegram_bot.games.may_join", open_to_all)


def _update(args: list[str]):
    update, context, message = Mock(), Mock(), Mock()
    message.reply_text = AsyncMock()
    message.delete = AsyncMock()
    update.effective_user = Mock(id=12345)
    update.message = message
    context.args = args
    return update, context, message


@patch("server.telegram_bot.games.api_post")
def test_join_sends_the_password_and_deletes_the_message(mock_post):
    mock_post.return_value = {"status": "ok"}
    update, context, message = _update(["7", "france", "open", "sesame"])
    asyncio.run(join(update, context))
    body = mock_post.call_args[0][1]
    assert body["power"] == "FRANCE" and body["join_password"] == "open sesame"
    message.delete.assert_awaited_once()


@patch("server.telegram_bot.games.api_post")
def test_a_message_that_cannot_be_deleted_still_joins(mock_post):
    mock_post.return_value = {"status": "ok"}
    update, context, message = _update(["7", "FRANCE", "pw12"])
    message.delete.side_effect = BadRequest("Message can't be deleted")
    asyncio.run(join(update, context))
    assert "You joined game 7 as FRANCE" in message.reply_text.call_args[0][0]


@patch("server.telegram_bot.games.api_post")
def test_no_password_sends_none_and_deletes_nothing(mock_post):
    mock_post.return_value = {"status": "ok"}
    update, context, message = _update(["7", "FRANCE"])
    asyncio.run(join(update, context))
    assert "join_password" not in mock_post.call_args[0][1]
    message.delete.assert_not_awaited()


@patch("server.telegram_bot.games.api_get")
def test_private_menu_offers_the_open_seats_and_asks_for_the_password_after(mock_get):
    mock_get.side_effect = lambda path: (
        {"private": True, "dummy_powers": ["TURKEY"]} if path.endswith("/state")
        else [{"power": "FRANCE", "user_id": 3}]
    )
    text, keyboard = _power_selection_prompt("7")
    assert "private" in text and "password" in text
    offered = [b.callback_data for row in keyboard.inline_keyboard for b in row]
    assert "join_game_7_ENGLAND" in offered
    assert "join_game_7_TURKEY" not in offered and "join_game_7_FRANCE" not in offered


def test_a_private_game_button_asks_for_the_password_then_joins_with_it():
    """Pressing "Join as ENGLAND" in a private game: the bot asks, the next
    message is the password -- deleted from the chat, sent with the join."""
    from server.telegram_bot import hub
    from server.telegram_bot.games import AWAITING, join_from_button

    context = Mock()
    context.user_data = {}
    query = Mock()
    query.from_user = Mock(id=12345, first_name="Pat", last_name=None, username="")
    query.edit_message_text = AsyncMock()
    with patch("server.telegram_bot.games.api_get", return_value={"private": True}):
        asyncio.run(join_from_button(query, context, "7", "ENGLAND"))
    assert "Send the password" in query.edit_message_text.call_args[0][0]
    assert context.user_data[AWAITING]["kind"] == "join_password"

    update, _ctx, message = _update([])
    update.effective_user = query.from_user
    message.text = "open sesame"
    update.effective_chat.send_message = AsyncMock()
    with patch("server.telegram_bot.games.api_post", return_value={"status": "ok"}) as post:
        assert asyncio.run(hub.handle_awaited_text(update, context)) is True
    assert post.call_args[0][1]["join_password"] == "open sesame"
    message.delete.assert_awaited_once()
    assert "You joined game 7 as ENGLAND" in update.effective_chat.send_message.call_args[0][0]
    assert AWAITING not in context.user_data


@patch("server.telegram_bot.games.api_get")
def test_a_random_powers_game_offers_one_join_button(mock_get):
    mock_get.side_effect = lambda path: (
        {"random_powers": True} if path.endswith("/state") else [{"power": "FRANCE", "seated": True}]
    )
    text, keyboard = _power_selection_prompt("7")
    assert "at random" in text
    offered = [b.callback_data for row in keyboard.inline_keyboard for b in row]
    assert offered == ["join_game_7_RANDOM", "back_to_games"]


@patch("server.telegram_bot.games.api_get")
def test_a_full_random_powers_game_says_so(mock_get):
    mock_get.side_effect = lambda path: (
        {"random_powers": True, "dummy_powers": ["TURKEY"]} if path.endswith("/state")
        else [{"power": p, "seated": True} for p in ("AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA")]
    )
    assert _power_selection_prompt("7") == ("Game 7 is full. All powers are taken.", None)


@patch("server.telegram_bot.games.api_post")
def test_a_random_join_sends_no_power_and_names_the_dealt_one(mock_post):
    mock_post.return_value = {"status": "ok", "power": "ITALY"}
    update, context, message = _update(["7", "random"])
    asyncio.run(join(update, context))
    assert "power" not in mock_post.call_args[0][1]
    assert "You joined game 7 as ITALY" in message.reply_text.call_args[0][0]


def _awaiting_update(text: str):
    from server.telegram_bot.games import AWAITING

    update, context, message = _update([])
    message.text = text
    update.effective_chat.send_message = AsyncMock()
    context.user_data = {AWAITING: {"kind": "join_password", "game_id": "7", "power": "ENGLAND"}}
    return update, context, message


def test_a_wrong_join_password_keeps_asking_until_cancelled():
    """EM3: a wrong password is not the end of the flow."""
    from server.telegram_bot import hub
    from server.telegram_bot.api_client import ApiError
    from server.telegram_bot.games import AWAITING

    update, context, _m = _awaiting_update("nope")
    err = ApiError("Wrong join password for game 7.", response=Mock(status_code=403))
    with patch("server.telegram_bot.games.api_post", side_effect=err):
        assert asyncio.run(hub.handle_awaited_text(update, context)) is True
    sent = update.effective_chat.send_message.call_args[0][0]
    assert "Wrong join password for game 7." in sent
    assert "Send the password again, or /cancel." in sent
    assert AWAITING in context.user_data

    cancel_update, _c, cancel_msg = _update([])
    asyncio.run(hub.cancel(cancel_update, context))
    assert AWAITING not in context.user_data
    assert cancel_msg.reply_text.call_args[0][0] == "OK, cancelled."


def test_another_join_failure_still_ends_the_flow():
    from server.telegram_bot import hub
    from server.telegram_bot.api_client import ApiError
    from server.telegram_bot.games import AWAITING

    update, context, _m = _awaiting_update("pw12")
    err = ApiError("Power is taken.", response=Mock(status_code=400))
    with patch("server.telegram_bot.games.api_post", side_effect=err):
        asyncio.run(hub.handle_awaited_text(update, context))
    assert "Send the password again" not in update.effective_chat.send_message.call_args[0][0]
    assert AWAITING not in context.user_data


@pytest.mark.parametrize("text", ["A PAR - BUR", "F NTH C A LON - NWY", "a par h", "F STP/SC - BOT", "BUILD A VIE", "D A PAR", "A PAR -> BUR", "A BUD S A VIE", "WAIVE"])
def test_order_like_text_points_at_the_order_commands(text):
    from server.telegram_bot.ui import ORDER_HINT, handle_menu_buttons

    update, context, message = _update([])
    message.text = text
    context.user_data = {}
    asyncio.run(handle_menu_buttons(update, context))
    assert message.reply_text.call_args[0][0] == ORDER_HINT
    assert "/orders A PAR - BUR" in ORDER_HINT and "/orderall" in ORDER_HINT
    button = message.reply_text.call_args[1]["reply_markup"].inline_keyboard[0][0]
    assert (button.text, button.callback_data) == ("🎮 My games", "my_games")


@pytest.mark.parametrize("text", ["hello", "Attack now", "France is great", "Add me", "A man walked in", "A lot of", "F you all", "D'accord", "B plan", "Build a wall", "waive the fee"])
def test_other_free_text_gets_the_generic_reply_with_the_button(text):
    from server.telegram_bot.ui import GENERIC_HINT, handle_menu_buttons

    update, context, message = _update([])
    message.text = text
    context.user_data = {}
    asyncio.run(handle_menu_buttons(update, context))
    assert message.reply_text.call_args[0][0] == GENERIC_HINT
    assert message.reply_text.call_args[1]["reply_markup"].inline_keyboard[0][0].callback_data == "my_games"


_USAGE = {
    join: "Usage: /join <game_id> [power] [password] -- the game id is a number.",
    replace: "Usage: /replace <game_id> <power> [password] -- the game id is a number.",
}


def _no_api():
    """The HTTP transport, mocked. ``DEFAULT`` makes ``patch.multiple`` hand back
    the mocks it creates (given explicit mocks, it returns an empty dict)."""
    return patch.multiple(api_client.requests, get=DEFAULT, post=DEFAULT, delete=DEFAULT)


@pytest.mark.parametrize("command", [join, replace], ids=["join", "replace"])
def test_an_invalid_game_id_still_deletes_the_password(command):
    """PR #604 follow-up: a typo in the id returned before the password was
    deleted, leaving it in the chat history."""
    update, context, message = _update(["7x", "FRANCE", "example-password"])
    with _no_api() as transport:
        asyncio.run(command(update, context))
    message.delete.assert_awaited_once()
    assert [c.args[0] for c in message.reply_text.await_args_list] == [_USAGE[command]]
    assert "example-password" not in _USAGE[command]
    assert sorted(transport) == ["delete", "get", "post"]
    assert [name for name, m in sorted(transport.items()) if m.called] == []


@pytest.mark.parametrize("command", [join, replace], ids=["join", "replace"])
def test_a_refused_deletion_still_gives_the_usage_reply(command):
    update, context, message = _update(["7x", "FRANCE", "example-password"])
    message.delete.side_effect = BadRequest("Message can't be deleted")
    with _no_api():
        asyncio.run(command(update, context))
    assert [c.args[0] for c in message.reply_text.await_args_list] == [_USAGE[command]]


@pytest.mark.parametrize("command", [join, replace], ids=["join", "replace"])
def test_an_invalid_id_without_a_password_deletes_nothing(command):
    update, context, message = _update(["7x", "FRANCE"])
    with _no_api():
        asyncio.run(command(update, context))
    message.delete.assert_not_awaited()
    assert [c.args[0] for c in message.reply_text.await_args_list] == [_USAGE[command]]
