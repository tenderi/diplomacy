"""The bot's player commands as a thin client: each one calls the right endpoint as
the right player, and turns the server's answer -- or its refusal, or its absence --
into a reply rather than an exception. Every HTTP call is mocked.
"""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
import requests

from server.telegram_bot import games as bot_games
from server.telegram_bot import messages as bot_messages
from server.telegram_bot import orders as bot_orders
from server.telegram_bot.api_client import ApiUnreachableError
from server.telegram_bot.link_account import link_account
from tests.reliability_helpers import delivered, queued, rejected

pytestmark = pytest.mark.unit

ME = 555
MY_GAMES = {"games": [{"game_id": "7", "power": "FRANCE"}]}


def _command(args: list[str] | None = None, text: str = "") -> tuple[Mock, Mock]:
    update, context = Mock(), Mock()
    update.effective_user = Mock(id=ME, full_name="Pat", first_name="Pat", last_name=None, username="pat")
    update.message.reply_text = AsyncMock()
    update.message.delete = AsyncMock()
    update.message.text = text
    update.effective_message = update.message
    update.effective_chat = Mock(type="private")
    context.args = args
    context.user_data = {}
    context.bot = Mock()
    return update, context


def _run(handler: Any, update: Mock, context: Mock) -> str:
    asyncio.run(handler(update, context))
    return update.message.reply_text.call_args[0][0]


def _http_error(status: int, detail: str) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    response._content = f'{{"detail": "{detail}"}}'.encode()
    return requests.HTTPError(detail, response=response)


class TestLink:
    def test_without_a_code_explains_where_to_get_one(self) -> None:
        with patch("server.telegram_bot.link_account.api_post") as post:
            reply = _run(link_account, *_command(text="/link"))
        post.assert_not_called()
        assert reply.startswith("Usage: /link <code>")

    def test_links_this_telegram_account_with_the_code(self) -> None:
        with patch("server.telegram_bot.link_account.api_post", return_value={"message": "Linked to pat@example.com."}) as post:
            reply = _run(link_account, *_command(text="/link 123456"))
        post.assert_called_once_with("/auth/telegram/link", {"telegram_id": str(ME), "code": "123456"})
        assert reply == "✅ Linked to pat@example.com."

    @pytest.mark.parametrize(("status", "expected"), [
        (409, "❌ Invalid or expired code"),  # a 409 relays the API's reason as given
        (400, "❌ Invalid or expired code. Get a new code from the web app (Link Telegram).\nDetails: Invalid or expired code"),
    ])
    def test_a_refusal_says_why(self, status: int, expected: str) -> None:
        error = _http_error(status, "Invalid or expired code")
        with patch("server.telegram_bot.link_account.api_post", side_effect=error):
            assert _run(link_account, *_command(text="/link 999999")) == expected


class TestMessages:
    @pytest.fixture(autouse=True)
    def _my_games(self) -> Any:
        with patch("server.telegram_bot.game_context.api_get", return_value=MY_GAMES):
            yield

    def test_a_leading_game_id_of_mine_picks_that_game(self) -> None:
        with patch.object(bot_messages, "api_post_reliable", return_value=delivered()) as post:
            reply = _run(bot_messages.message, *_command(["7", "germany", "Belgium", "is", "yours"]))
        endpoint, body = post.call_args[0]
        assert (endpoint, body) == ("/games/7/message", {"telegram_id": str(ME), "recipient_power": "GERMANY", "text": "Belgium is yours"})
        assert post.call_args[1]["chat_id"] == ME
        assert reply == 'Message sent to GERMANY in game 7: "Belgium is yours"'

    def test_without_a_game_id_it_goes_to_the_current_game(self) -> None:
        with patch.object(bot_messages, "api_post_reliable", return_value=delivered()) as post:
            _run(bot_messages.broadcast, *_command(["Peace", "in", "our", "time"]))
        assert post.call_args[0] == ("/games/7/broadcast", {"telegram_id": str(ME), "text": "Peace in our time"})

    @pytest.mark.parametrize(("handler", "args", "usage"), [
        (bot_messages.message, ["GERMANY"], "Usage: /message [game_id] <power> <text>"),
        (bot_messages.broadcast, ["7"], "Usage: /broadcast [game_id] <text>"),
    ])
    def test_too_few_words_is_usage_not_a_send(self, handler: Any, args: list[str], usage: str) -> None:
        with patch.object(bot_messages, "api_post_reliable") as post:
            assert _run(handler, *_command(args)).startswith(usage)
        post.assert_not_called()

    def test_a_refused_message_shows_the_servers_reason(self) -> None:
        with patch.object(bot_messages, "api_post_reliable", return_value=rejected("Recipient seat is vacant")):
            assert _run(bot_messages.message, *_command(["ITALY", "hi"])) == "Message error: Recipient seat is vacant"

    def test_offline_with_no_cache_a_numeric_game_id_is_trusted_and_queued(self) -> None:
        with patch("server.telegram_bot.messages.fetch_user_games", side_effect=ApiUnreachableError("down")), \
             patch.object(bot_messages, "api_post_reliable", return_value=queued()) as post:
            reply = _run(bot_messages.message, *_command(["12", "ITALY", "hello"]))
        assert post.call_args[0][0] == "/games/12/message"
        assert "queued" in reply.lower()

    def test_offline_with_no_cache_and_no_game_id_says_so(self) -> None:
        with patch("server.telegram_bot.messages.fetch_user_games", side_effect=ApiUnreachableError("down")), \
             patch.object(bot_messages, "api_post_reliable") as post:
            assert _run(bot_messages.message, *_command(["ITALY", "hello"])).startswith("⚠️ The game server is unreachable")
        post.assert_not_called()

    def test_messages_names_each_sender(self) -> None:
        def fake_get(path: str, **kw: Any) -> Any:
            if path.startswith("/games/7/messages"):
                # The reader is passed as ``telegram_id=``, which is what makes
                # api_get add the bot secret. Built into the URL instead, the
                # API saw an anonymous reader and hid every private message.
                assert (path, kw) == ("/games/7/messages", {"telegram_id": str(ME)})
                return {"messages": [
                    # A public game names the sender; an anonymous one sends the power alone.
                    {"timestamp": "t1", "sender_power": "GERMANY", "sender_name": "Anna",
                     "recipient_power": "FRANCE", "text": "Hi"},
                    {"timestamp": "t2", "sender_power": "FRANCE", "sender_name": None,
                     "recipient_power": None, "text": "All: peace"},
                    # A sender who has since left holds no seat.
                    {"timestamp": "t3", "sender_power": None, "sender_name": None,
                     "recipient_power": "GERMANY", "text": "?"},
                    # A rumour: the server names its sender only to the sender.
                    {"timestamp": "t4", "sender_power": None, "sender_name": None, "anonymous": True,
                     "recipient_power": None, "text": "Italy will stab"},
                    {"timestamp": "t5", "sender_power": "FRANCE", "sender_name": "Pat", "anonymous": True,
                     "recipient_power": None, "text": "Russia is bluffing"},
                ]}
            raise AssertionError(f"unexpected endpoint {path}")
        with patch.object(bot_messages, "api_get", side_effect=fake_get):
            reply = _run(bot_messages.messages, *_command([]))
        assert reply.splitlines() == [
            "Messages for game 7 (times in UTC):",
            "[t1] GERMANY (Anna) -> FRANCE: Hi",
            "[t2] FRANCE -> ALL: All: peace",
            "[t3] Unknown -> GERMANY: ?",
            "[t4] 🕵️ Rumour -> ALL: Italy will stab",
            "[t5] 🕵️ Rumour (you, FRANCE) -> ALL: Russia is bluffing",
        ]

    @pytest.mark.parametrize("args", [["Italy", "will", "stab"], ["7", "Italy", "will", "stab"]])
    def test_rumour_is_an_anonymous_broadcast(self, args: list[str]) -> None:
        with patch.object(bot_messages, "api_post_reliable", return_value=delivered()) as post:
            reply = _run(bot_messages.rumour, *_command(args))
        endpoint, body = post.call_args[0]
        assert (endpoint, body) == ("/games/7/broadcast", {"telegram_id": str(ME), "text": "Italy will stab", "anonymous": True})
        assert post.call_args[1]["description"] == 'rumour in game 7: "Italy will stab"'
        assert reply == '🕵️ Rumour spread in game 7: nobody is told it came from you. "Italy will stab"'

    def test_rumour_without_text_is_usage_not_a_send(self) -> None:
        with patch.object(bot_messages, "api_post_reliable") as post:
            assert _run(bot_messages.rumour, *_command(["7"])) == (
                "Usage: /rumour [game_id] <text>\n\n"
                "Every player (and the game's group) reads it, and nobody is told who sent it."
            )
        post.assert_not_called()

    def test_a_refused_rumour_shows_the_servers_reason(self) -> None:
        with patch.object(bot_messages, "api_post_reliable", return_value=rejected("Sender not in game")):
            assert _run(bot_messages.rumour, *_command(["hi"])) == "Rumour error: Sender not in game"

    def test_a_long_log_keeps_the_newest_whole_messages_that_fit(self) -> None:
        # Six 3000-character messages (two code units per emoji: 6000 for Telegram)
        # can't share one Telegram message: only the newest is kept, whole.
        log = [{"timestamp": f"t{i}", "sender_power": "FRANCE", "sender_name": None,
                "recipient_power": None, "text": f"{i}" + "😀" * 1500} for i in range(6)]
        with patch.object(bot_messages, "api_get", return_value={"messages": log}):
            reply = _run(bot_messages.messages, *_command([]))
        assert reply.splitlines() == [
            "Messages for game 7 (times in UTC):",
            "(5 older not shown)",
            "[t5] FRANCE -> ALL: 5" + "😀" * 1500,
        ]

    def test_message_times_are_short_and_in_utc(self) -> None:
        # The API sends naive UTC isoformat; an aware value is converted to UTC.
        log = [{"timestamp": ts, "sender_power": "FRANCE", "sender_name": None,
                "recipient_power": None, "text": "hi"}
               for ts in ("2026-10-05T14:03:27.512345", "2026-12-31T23:59:00+02:00", "2027-01-01T00:00:00")]
        with patch.object(bot_messages, "api_get", return_value={"messages": log}):
            reply = _run(bot_messages.messages, *_command([]))
        assert reply.splitlines() == [
            "Messages for game 7 (times in UTC):",
            "[5 Oct 14:03] FRANCE -> ALL: hi",
            "[31 Dec 21:59] FRANCE -> ALL: hi",
            "[1 Jan 00:00] FRANCE -> ALL: hi",
        ]

    def test_no_messages_yet(self) -> None:
        with patch.object(bot_messages, "api_get", return_value={"messages": []}):
            assert _run(bot_messages.messages, *_command([])) == "No messages in game 7 yet."


class TestSeats:
    def test_quit_leaves_the_named_game(self) -> None:
        with patch.object(bot_games, "api_post", return_value={"status": "ok"}) as post:
            assert _run(bot_games.quit, *_command(["7"])) == (
                "You have left Game 7. Your seat is vacant: in a game that has started, "
                "your units hold every turn until someone takes the seat with "
                "/replace 7 <power>. To give up for good instead, use /concede 7."
            )
        post.assert_called_once_with("/games/7/quit", {"telegram_id": str(ME), "game_id": 7})

    def test_quit_explains_the_servers_refusal(self) -> None:
        with patch.object(bot_games, "api_post", side_effect=_http_error(404, "Player not found in game")):
            assert _run(bot_games.quit, *_command(["7"])) == "You are not in Game 7."

    @pytest.mark.parametrize(("handler", "args", "usage"), [
        (bot_games.quit, [], "Usage: /quit <game_id>"),
        (bot_games.replace, ["7"], "Usage: /replace <game_id> <power> [password]"),
        (bot_games.join, [], "Usage: /join <game_id> [power] [password]"),
    ])
    def test_missing_arguments_is_usage(self, handler: Any, args: list[str], usage: str) -> None:
        with patch.object(bot_games, "api_post") as post:
            assert _run(handler, *_command(args)).startswith(usage)
        post.assert_not_called()

    def test_replace_with_a_password_sends_it_and_deletes_the_message(self) -> None:
        update, context = _command(["7", "italy", "open", "sesame"])
        with patch.object(bot_games, "api_post", return_value={"status": "ok"}) as post:
            reply = _run(bot_games.replace, update, context)
        post.assert_called_once_with("/games/7/replace", {"telegram_id": str(ME), "power": "ITALY", "join_password": "open sesame"})
        update.message.delete.assert_awaited_once()
        assert reply == "✅ Successfully replaced player for ITALY in Game 7!"

    def test_join_of_an_anonymous_game_says_so_in_the_reply(self) -> None:
        with patch.object(bot_games, "api_get", return_value={"linked": False}), \
             patch.object(bot_games, "ensure_registered"), \
             patch.object(bot_games, "api_post", return_value={"status": "ok", "anonymous": True}), \
             patch.object(bot_games, "set_current_game"):
            reply = _run(bot_games.join, *_command(["7", "austria"]))
        assert reply == (
            "🎉 You joined game 7 as AUSTRIA! Open it any time with /game 7. "
            "It is anonymous: the other players know you only as your power."
        )

    def test_join_with_a_power_joins_and_remembers_the_game(self) -> None:
        with patch.object(bot_games, "api_get", return_value={"linked": False}), \
             patch.object(bot_games, "ensure_registered"), \
             patch.object(bot_games, "api_post", return_value={"status": "ok"}) as post, \
             patch.object(bot_games, "set_current_game") as remember:
            reply = _run(bot_games.join, *_command(["7", "austria"]))
        post.assert_called_once_with("/games/7/join", {"telegram_id": str(ME), "game_id": 7, "power": "AUSTRIA"})
        remember.assert_called_once_with(str(ME), "7")
        assert reply == "🎉 You joined game 7 as AUSTRIA! Open it any time with /game 7."

    def test_join_refuses_a_game_from_a_group_you_are_not_in(self) -> None:
        update, context = _command(["7", "AUSTRIA"])
        context.bot.get_chat_member = AsyncMock(return_value=Mock(status="left"))
        with patch.object(bot_games, "api_get", return_value={"linked": True, "channel_id": "-100"}), \
             patch.object(bot_games, "api_post") as post:
            assert _run(bot_games.join, update, context) == bot_games.NOT_IN_GROUP
        post.assert_not_called()
        context.bot.get_chat_member.assert_awaited_once_with("-100", ME)


class TestOrderReadouts:
    @pytest.fixture(autouse=True)
    def _my_games(self) -> Any:
        with patch("server.telegram_bot.game_context.api_get", return_value=MY_GAMES):
            yield

    def test_myorders_lists_this_phases_orders(self) -> None:
        with patch.object(bot_orders, "api_get", return_value={"orders": ["A PAR - BUR", "F BRE H"]}) as get:
            reply = _run(bot_orders.myorders, *_command([]))
        get.assert_called_once_with("/games/7/orders/FRANCE", telegram_id=str(ME))
        assert reply == "Your orders in game 7 (FRANCE):\nA PAR - BUR\nF BRE H"

    def test_myorders_with_none_yet(self) -> None:
        with patch.object(bot_orders, "api_get", return_value={"orders": []}):
            assert _run(bot_orders.myorders, *_command([])) == "You have not submitted any orders in game 7 this turn."

    def test_orderhistory_is_in_turn_order_not_string_order(self) -> None:
        history = {str(t): {"FRANCE": [f"order {t}"]} for t in (10, 2, 1)}
        with patch.object(bot_orders, "api_get", return_value={"order_history": history}):
            reply = _run(bot_orders.orderhistory, *_command([]))
        assert [line for line in reply.splitlines() if line.startswith("Turn")] == ["Turn 1:", "Turn 2:", "Turn 10:"]

    def test_orderhistory_labels_turns_by_phase_code(self) -> None:
        """BA7: "S1901M", not the internal turn counter; the counter only where the
        API has no phase for a turn."""
        history = {"0": {"FRANCE": ["A PAR - BUR"]}, "1": {"FRANCE": ["A BUR - MUN"]}, "2": {"FRANCE": ["A MUN H"]}}
        phases = {"0": "S1901M", "1": "F1901M"}
        with patch.object(bot_orders, "api_get", return_value={"order_history": history, "phases": phases}):
            reply = _run(bot_orders.orderhistory, *_command([]))
        assert reply == (
            "Order history for game 7:\n"
            "\nSpring 1901 movement (S1901M):\n  FRANCE:\n    A PAR - BUR\n"
            "\nFall 1901 movement (F1901M):\n  FRANCE:\n    A BUR - MUN\n"
            "\nTurn 2:\n  FRANCE:\n    A MUN H"
        )

    def test_a_long_history_keeps_the_latest_turns(self) -> None:
        history = {str(t): {"FRANCE": [f"A PAR H  # turn {t:03d} " + "x" * 80]} for t in range(80)}
        with patch.object(bot_orders, "api_get", return_value={"order_history": history}):
            reply = _run(bot_orders.orderhistory, *_command([]))
        assert len(reply) <= 4000
        assert reply.startswith("Order history for game 7:\n(Earlier turns are left out to fit one message.)\n\nTurn ")
        assert "turn 079" in reply and "turn 000" not in reply
        # EW8: whole turns only -- every kept turn has its header, power and order.
        kept = [line for line in reply.splitlines() if line.startswith("Turn ")]
        assert len(kept) == reply.count("  FRANCE:") == reply.count("    A PAR H  # turn ")
        assert kept[-1] == "Turn 79:"

    @pytest.mark.parametrize(("outcome", "expected"), [
        (delivered(), "Your orders for this turn have been cleared."),
        (rejected("Not your power"), "Error clearing orders: Not your power"),
    ])
    def test_clearorders(self, outcome: Any, expected: str) -> None:
        with patch.object(bot_orders, "api_post_reliable", return_value=outcome) as post:
            assert _run(bot_orders.clearorders, *_command([])) == expected
        assert post.call_args[0] == ("/games/7/orders/FRANCE/clear", {"telegram_id": str(ME)})

    def test_viewmap_sends_the_resolved_games_map(self) -> None:
        update, context = _command([])
        with patch("server.telegram_bot.maps.send_game_map", new=AsyncMock()) as send:
            asyncio.run(bot_orders.viewmap(update, context))
        send.assert_awaited_once_with(update, context, "7")


class TestDemoAndDebug:
    def test_a_demo_is_germany_against_six_computer_seats(self) -> None:
        from server.telegram_bot import admin as bot_admin
        update, context = _command()
        update.callback_query = None
        with patch.object(bot_admin, "ensure_registered"), \
             patch.object(bot_admin, "api_post", return_value={
                 "game_id": 31, "seat": {"status": "ok", "power": "GERMANY", "reason": None},
             }) as post, \
             patch.object(bot_admin, "set_current_game") as remember:
            asyncio.run(bot_admin.start_demo_game(update, context))
        # One call: creating the game seats its creator as Germany (DV4c).
        post.assert_called_once_with("/games/create", {
            "map_name": "demo", "telegram_id": str(ME),
            "dummy_powers": ["AUSTRIA", "ENGLAND", "FRANCE", "ITALY", "RUSSIA", "TURKEY"],
            "auto_process": True, "power": "GERMANY",
        })
        remember.assert_called_once_with(str(ME), "31")
        markup = update.message.reply_text.call_args[1]["reply_markup"]
        assert [b.callback_data for row in markup.inline_keyboard for b in row] == ["g|31|all|n", "g|31|map", "g|31|hub|n", "demo_help_31"]

    def test_a_demo_whose_creator_was_not_seated_says_why(self) -> None:
        from server.telegram_bot import admin as bot_admin
        update, context = _command()
        update.callback_query = None
        with patch.object(bot_admin, "ensure_registered"), \
             patch.object(bot_admin, "api_post", return_value={
                 "game_id": 31, "seat": {"status": "not_seated", "power": None, "reason": "Power already taken"},
             }), \
             patch.object(bot_admin, "set_current_game") as remember:
            asyncio.run(bot_admin.start_demo_game(update, context))
        remember.assert_not_called()
        assert update.message.reply_text.call_args[0][0] == "❌ Could not start a demo game: Power already taken"

    def test_a_demo_that_cannot_start_says_so(self) -> None:
        from server.telegram_bot import admin as bot_admin
        update, context = _command()
        update.callback_query = None
        with patch.object(bot_admin, "ensure_registered"), \
             patch.object(bot_admin, "api_post", side_effect=requests.ConnectionError("down")):
            asyncio.run(bot_admin.start_demo_game(update, context))
        assert update.message.reply_text.call_args[0][0] == "❌ Could not start a demo game: down"

    def test_debug_shows_your_telegram_id_as_plain_text(self) -> None:
        from server.telegram_bot import admin as bot_admin
        update, context = _command()
        update.effective_user.full_name = "Pat *the* _Great_"
        reply = _run(bot_admin.debug_command, update, context)
        assert f"User ID: {ME}" in reply and "Pat *the* _Great_" in reply
        assert "parse_mode" not in update.message.reply_text.call_args[1]
