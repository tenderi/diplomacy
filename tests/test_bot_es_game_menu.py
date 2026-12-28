"""Track ES5-ES8: the bot's game menu and game commands (draw confirmation, the
"process now" warning for the caller's own power, concede in a finished game,
bare /deadline). ES9 (the demo start's single message) is in test_creator_joins."""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from server.telegram_bot import games, hub

pytestmark = pytest.mark.unit

ME = 4242
ONE_GAME = {"games": [{"game_id": "12", "power": "GERMANY"}]}
TWO_GAMES = {"games": [{"game_id": "12", "power": "GERMANY"}, {"game_id": "5", "power": "FRANCE"}]}


def _command(args: list[str] | None = None) -> tuple[Mock, Mock]:
    update, context = Mock(), Mock()
    update.effective_user = Mock(id=ME)
    update.message.reply_text = AsyncMock()
    context.args = args
    return update, context


def _buttons(markup: Any) -> list[tuple[str, str]]:
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def _press(data: str) -> Mock:
    query = Mock(data=data)
    query.from_user = Mock(id=ME)
    query.message = Mock(text="menu")
    query.edit_message_text = AsyncMock()
    return query


# -- ES5 ---------------------------------------------------------------------------

def test_a_draw_vote_that_would_end_the_game_asks_first() -> None:
    update, context = _command([])
    status = {"votes": ["FRANCE"], "required": ["FRANCE", "GERMANY"], "missing": ["GERMANY"]}
    with patch("server.telegram_bot.game_context.api_get", return_value=ONE_GAME), \
            patch.object(games, "api_get", return_value=status), \
            patch.object(games, "api_post") as post:
        asyncio.run(games.draw(update, context))
    post.assert_not_called()
    args, kwargs = update.message.reply_text.call_args
    assert args[0] == "Your vote would end game 12 as a draw among the surviving powers, at once. End the game now?"
    assert _buttons(kwargs["reply_markup"]) == [("🕊️ Yes, end it as a draw", "g|12|drok"), ("No, play on", "g|12|hub")]


def test_a_draw_vote_that_is_not_the_last_is_recorded_at_once() -> None:
    update, context = _command([])
    status = {"votes": [], "required": ["FRANCE", "GERMANY"], "missing": ["FRANCE", "GERMANY"]}
    result = {"votes": ["GERMANY"], "required": ["FRANCE", "GERMANY"], "quorum_reached": False}
    with patch("server.telegram_bot.game_context.api_get", return_value=ONE_GAME), \
            patch.object(games, "api_get", return_value=status), \
            patch.object(games, "api_post", return_value=result) as post:
        asyncio.run(games.draw(update, context))
    post.assert_called_once()
    assert update.message.reply_text.call_args[0][0].startswith("🗳️ Your draw vote for Game 12 has been recorded.")


def test_confirming_the_draw_posts_the_vote() -> None:
    result = {"quorum_reached": True, "winners": ["FRANCE", "GERMANY"]}
    with patch.object(games, "api_post", return_value=result) as post:
        text, mode = games.post_draw_vote("12", "GERMANY", str(ME), True)
    post.assert_called_once_with("/games/12/draw_vote", {"power": "GERMANY", "vote": True, "telegram_id": str(ME)})
    assert mode == "Markdown"
    assert text.startswith("🕊️ *Draw reached in Game 12!*")


def test_the_draw_confirm_button_casts_the_vote() -> None:
    query = _press("g|12|drok")
    with patch("server.telegram_bot.game_context.api_get", return_value=ONE_GAME), \
            patch.object(hub, "post_draw_vote", return_value=("done", None)) as cast:
        asyncio.run(hub.handle_game_callback(query, Mock(user_data={}), "g|12|drok"))
    cast.assert_called_once_with("12", "GERMANY", str(ME), True)
    assert query.edit_message_text.call_args[0][0] == "done"


def _agree(status: dict, would_end: bool = False, data: str = "g|12|dr|S1901M|n") -> tuple[Mock, Mock]:
    query = _press(data)
    query.message.reply_text = AsyncMock()
    with patch("server.telegram_bot.game_context.api_get", return_value=ONE_GAME), \
            patch.object(hub, "api_get", return_value=status), \
            patch.object(hub, "_draw_would_end", return_value=would_end), \
            patch.object(hub, "post_draw_vote", return_value=("done", None)) as cast:
        asyncio.run(hub.handle_game_callback(query, Mock(user_data={}), data))
    return query, cast


LIVE = {"phase": "S1901M", "game_status": "ACTIVE"}


def test_the_agree_button_under_a_draw_dm_casts_a_vote_that_is_not_the_last() -> None:
    query, cast = _agree(LIVE)
    cast.assert_called_once_with("12", "GERMANY", str(ME), True)
    assert query.message.reply_text.call_args[0][0] == "done"


def test_the_agree_button_asks_first_when_the_vote_would_end_the_game() -> None:
    query, cast = _agree(LIVE, would_end=True)
    cast.assert_not_called()
    assert query.message.reply_text.call_args[0][0] == games.draw_confirm_prompt("12")


def test_an_agree_button_from_an_earlier_phase_votes_nothing() -> None:
    query, cast = _agree({"phase": "F1902M", "game_status": "ACTIVE"})
    cast.assert_not_called()
    assert query.message.reply_text.call_args[0][0] == (
        "That draw vote was for Spring 1901 movement, which is over. "
        "Nothing was voted; use /draw to vote in the current phase."
    )


def test_an_agree_button_after_the_game_ended_refuses() -> None:
    query, cast = _agree({"phase": "S1901M", "game_status": "COMPLETED"})
    cast.assert_not_called()
    assert query.message.reply_text.call_args[0][0] == "Game 12 is over: there is nothing left to vote on."


def test_status_hides_the_draw_line_until_somebody_has_voted() -> None:
    def get(path: str, **_kw: Any) -> Any:
        if path.endswith("/draw_vote_status"):
            return {"votes": [], "required": ["GERMANY", "FRANCE"]}
        if path.endswith("/state"):
            return {"phase": "S1901M", "phase_type": "MOVEMENT", "status": "ACTIVE"}
        return None

    with patch.object(games, "api_get", side_effect=get):
        assert "Draw vote" not in games.status_text("12", "GERMANY", "5")

    def voted(path: str, **kw: Any) -> Any:
        if path.endswith("/draw_vote_status"):
            return {"votes": ["FRANCE"], "required": ["GERMANY", "FRANCE"]}
        if path.endswith("/state"):
            return {"phase": "S1901M", "phase_type": "MOVEMENT", "status": "ACTIVE"}
        return None

    with patch.object(games, "api_get", side_effect=voted):
        assert "🕊️ *Draw vote:* 1/2 voted for draw (FRANCE)" in games.status_text("12", "GERMANY", "5")


# -- ES6 ---------------------------------------------------------------------------

def _process_prompt(status: dict, power: str = "GERMANY") -> str:
    sent: list[str] = []

    async def send(text: str, reply_markup: Any = None, parse_mode: Any = None) -> None:
        sent.append(text)

    with patch.object(hub, "api_get", return_value=status):
        asyncio.run(hub._process_turn(send, str(ME), "12", None, power))
    return sent[0]


def test_process_now_says_you_for_the_callers_own_power() -> None:
    text = _process_prompt({"phase": "S1901M", "missing": ["GERMANY"], "waiting": ["GERMANY"]})
    assert text == (
        "⚠️ You haven't ordered yet: if you process now, your units will hold.\n"
        "✋ you asked to wait before the turn is processed. Process anyway?"
    )


def test_process_now_still_names_the_other_powers() -> None:
    text = _process_prompt({"phase": "S1901M", "missing": ["FRANCE", "GERMANY"], "waiting": ["FRANCE"]})
    assert text == (
        "⚠️ You haven't ordered yet: if you process now, your units will hold.\n"
        "⚠️ Still waiting on: FRANCE. If you process now, their units will hold.\n"
        "✋ FRANCE asked to wait before the turn is processed. Process anyway?"
    )


def _keyboard(only_human: bool) -> list[str]:
    status = {"auto_process": True, "waiting": [], "missing": []}
    markup = hub._hub_keyboard("12", "GERMANY", {"status": "ACTIVE"}, status, True, None, False, only_human)
    return [data for _, data in _buttons(markup)]


def test_the_only_human_is_not_offered_wait_for_me() -> None:
    assert "g|12|nr" not in _keyboard(only_human=True)
    assert "g|12|nr" in _keyboard(only_human=False)


def test_only_human_counts_seated_players() -> None:
    demo = [{"power": "GERMANY", "seated": True}, {"power": "FRANCE", "seated": False}]
    with patch.object(hub, "api_get", return_value=demo):
        assert hub._only_human("12") is True
    two = [{"power": "GERMANY", "seated": True}, {"power": "FRANCE", "seated": True}]
    with patch.object(hub, "api_get", return_value=two):
        assert hub._only_human("12") is False


# -- ES7 ---------------------------------------------------------------------------

def test_concede_in_a_finished_game_is_refused_up_front() -> None:
    update, context = _command([])
    with patch("server.telegram_bot.game_context.api_get", return_value=ONE_GAME), \
            patch.object(hub, "api_get", return_value={"status": "COMPLETED"}):
        asyncio.run(hub.concede(update, context))
    args, kwargs = update.message.reply_text.call_args
    assert args[0] == "Game 12 is over: there is nothing left to concede."
    assert "reply_markup" not in kwargs


def test_the_concede_button_of_a_finished_game_is_refused_too() -> None:
    query = _press("g|12|cd")
    with patch("server.telegram_bot.game_context.api_get", return_value=ONE_GAME), \
            patch.object(hub, "api_get", return_value={"status": "COMPLETED"}):
        asyncio.run(hub.handle_game_callback(query, Mock(user_data={}), "g|12|cd"))
    assert query.edit_message_text.call_args[0][0] == "Game 12 is over: there is nothing left to concede."


def test_a_finished_games_menu_has_no_concede_button() -> None:
    markup = hub._hub_keyboard("12", "GERMANY", {"status": "COMPLETED"}, None, True)
    assert "g|12|cd" not in [d for _, d in _buttons(markup)]


# -- ES8 ---------------------------------------------------------------------------

def test_bare_deadline_shows_the_current_games_deadline() -> None:
    update, context = _command([])
    with patch("server.telegram_bot.game_context.api_get", return_value=ONE_GAME), \
            patch.object(games, "api_get", return_value={"deadline": None}):
        asyncio.run(games.deadline(update, context))
    assert update.message.reply_text.call_args_list[0][0][0].startswith("Game 12 has no deadline")


def test_a_lone_number_that_is_not_a_game_gets_the_current_games_syntax() -> None:
    update, context = _command(["24"])
    with patch("server.telegram_bot.game_context.api_get", return_value=ONE_GAME):
        asyncio.run(games.deadline(update, context))
    assert update.message.reply_text.call_args[0][0] == (
        "You are not in game 24. To set game 12's deadline to 24 hours: /deadline 12 24"
    )


def test_a_lone_number_with_no_current_game_just_says_so() -> None:
    update, context = _command(["24"])
    with patch("server.telegram_bot.game_context.api_get", return_value=TWO_GAMES), \
            patch("server.telegram_bot.game_context.current_game", return_value=None):
        asyncio.run(games.deadline(update, context))
    assert update.message.reply_text.call_args[0][0] == "You are not in game 24."


def test_the_deadline_usage_says_bare_deadline_shows_the_current_games() -> None:
    assert "/deadline [<game_id>] - show the current deadline" in games._DEADLINE_USAGE


def test_deadline_on_an_ended_game_says_the_game_is_over() -> None:
    update, context = _command([])
    with patch("server.telegram_bot.game_context.api_get", return_value=ONE_GAME), \
            patch.object(games, "api_get", return_value={"deadline": None, "game_status": "completed"}):
        asyncio.run(games.deadline(update, context))
    assert update.message.reply_text.call_args_list[0][0][0] == "Game 12 is over, so it has no deadline."
