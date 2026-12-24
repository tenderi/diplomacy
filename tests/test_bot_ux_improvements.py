"""Tests for Track E / E3 Telegram bot UX fixes.

Thin-client tests -- the bot never touches the engine or DB directly, so
every HTTP call is mocked. As with ``test_draw_vote_bot.py`` and
``test_interactive_orders.py``, ``server.telegram_bot.game_context.api_get``
(used by ``resolve_game_and_power``) and a given module's own
``api_get``/``api_post`` references are separate patch targets and both must
be patched independently where a code path uses both.

Covers:
- E3a: ``api_client`` surfaces the server's JSON ``detail`` instead of a bare
  HTTP status line, and the two "unregistered user tries to join" call sites
  add a /register hint on 401.
- E3b: user-controlled text (Telegram display names, broadcast/proposal
  text, channel names) is Markdown-escaped before being sent with
  ``parse_mode='Markdown'``.
- E3c: ``/messages`` shows the sender's power, not just the recipient.
- E3d: ``/processturn`` reports a dislodged/standoff summary afterwards.
- E3e: ``/processturn`` asks for confirmation before processing when some
  active power hasn't submitted orders yet.
- E3f: the bot registers a curated command list with Telegram.
- E3g: ``/order`` accepts an optional leading numeric game id and
  semicolon-separated orders (matching docs/TELEGRAM_BOT_COMMANDS.md), and
  ``/join <game_id>`` (no power) shows the power-selection menu.
"""
from __future__ import annotations

import asyncio
from unittest.mock import ANY, AsyncMock, Mock, patch

import pytest
from telegram.error import TelegramError
import requests

from server.telegram_bot import app as bot_app
from server.telegram_bot.api_client import ApiError, api_get, api_post
from server.telegram_bot.games import join, players, start
from server.telegram_bot.messages import messages
from server.telegram_bot.orders import order, processturn, run_process_turn
from tests.reliability_helpers import delivered

pytestmark = pytest.mark.unit


def _make_update_and_context(user_id: int = 12345, args=None, first_name="Test", last_name=None):
    update = Mock()
    context = Mock()
    context.args = args
    context.user_data = {}

    message = Mock()
    message.reply_text = AsyncMock()
    user = Mock()
    user.id = user_id
    user.first_name = first_name
    user.last_name = last_name
    user.username = "testuser"

    update.effective_user = user
    update.message = message
    return update, context, message


def _mock_response(status_code: int, json_body=None, text_body: str = "") -> Mock:
    resp = Mock(spec=requests.Response)
    resp.status_code = status_code
    resp.ok = status_code < 400
    resp.request = Mock()
    resp.text = text_body
    if json_body is not None:
        resp.json.return_value = json_body
    else:
        resp.json.side_effect = ValueError("no JSON body")

    def _raise() -> None:
        if status_code >= 400:
            raise requests.HTTPError(f"{status_code} Client Error: X for url: http://test", response=resp)

    resp.raise_for_status.side_effect = _raise
    return resp



@pytest.fixture(autouse=True)
def _no_group(monkeypatch):
    """These games belong to no Telegram group (group rules: test_telegram_groups.py)."""
    async def open_to_all(*_a, **_kw):
        return True

    monkeypatch.setattr("server.telegram_bot.games.may_join", open_to_all)


# ---------------------------------------------------------------------------
# E3a -- api_client.py surfaces the server's `detail`
# ---------------------------------------------------------------------------


class TestApiClientErrorDetail:
    def test_api_post_error_message_is_server_detail_not_status_line(self):
        resp = _mock_response(401, json_body={"detail": "Not authenticated"})
        with patch("requests.post", return_value=resp):
            with pytest.raises(ApiError) as exc_info:
                api_post("/games/1/join", {"telegram_id": "5"})
        assert str(exc_info.value) == "Not authenticated"
        # Still a requests.HTTPError -- existing `except requests.HTTPError`
        # call sites (link_account.py) must keep working unchanged.
        assert isinstance(exc_info.value, requests.HTTPError)
        assert exc_info.value.response.status_code == 401

    def test_api_get_error_message_is_server_detail(self):
        resp = _mock_response(403, json_body={"detail": "Sender not in game"})
        with patch("requests.get", return_value=resp):
            with pytest.raises(ApiError) as exc_info:
                api_get("/games/1/messages")
        assert str(exc_info.value) == "Sender not in game"

    def test_falls_back_to_generic_message_when_body_is_not_json(self):
        resp = _mock_response(500, json_body=None)
        with patch("requests.post", return_value=resp):
            with pytest.raises(ApiError) as exc_info:
                api_post("/games/1/process_turn", {})
        # No `detail` available -- falls back to the plain HTTPError text,
        # not a crash inside the error-handling path itself.
        assert "500" in str(exc_info.value)

    def test_falls_back_when_json_body_has_no_detail_key(self):
        resp = _mock_response(400, json_body={"unrelated": "field"})
        with patch("requests.post", return_value=resp):
            with pytest.raises(ApiError) as exc_info:
                api_post("/games/1/join", {"telegram_id": "5"})
        assert "400" in str(exc_info.value)

    @patch("server.telegram_bot.games.api_post")
    def test_join_shows_the_servers_detail(self, mock_post):
        """/join registers the player itself now, so the reply carries the
        server's reason rather than a "try /register" hint."""
        mock_post.side_effect = [{"status": "ok"}, ApiError("Power already taken", response=Mock(status_code=409))]
        update, context, message = _make_update_and_context(args=["1", "FRANCE"])

        asyncio.run(join(update, context))

        text = message.reply_text.call_args[0][0]
        assert "Power already taken" in text
        assert mock_post.call_args_list[0][0][0] == "/users/persistent_register"

    def test_app_join_callback_shows_the_servers_detail(self):
        """The inline 'Find a game' -> select power -> join_game_ callback."""
        query = Mock()
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.data = "join_game_1_FRANCE"
        query.from_user = Mock(id=12345, first_name="T", last_name=None, username="")

        update = Mock()
        update.callback_query = query
        context = Mock()
        context.user_data = {}

        with patch("server.telegram_bot.games.api_get", return_value={"private": False}), \
             patch("server.telegram_bot.games.api_post") as mock_post:
            mock_post.side_effect = [{"status": "ok"}, ApiError("Power already taken", response=Mock(status_code=409))]
            asyncio.run(bot_app.button_callback(update, context))

        text = query.edit_message_text.call_args[0][0]
        assert "Power already taken" in text


# ---------------------------------------------------------------------------
# E3b -- Markdown escaping of user-controlled text
# ---------------------------------------------------------------------------


class TestMarkdownEscaping:
    @patch("server.telegram_bot.games.api_post")
    def test_registration_neither_sends_nor_echoes_the_telegram_name(self, mock_post):
        """The system holds no real names: /start's registration sends only the
        Telegram id, and the welcome does not repeat the profile name."""
        mock_post.return_value = {"status": "ok"}
        update, context, message = _make_update_and_context(first_name="John_Snow*Bot", args=[])
        update.effective_chat = Mock(type="private")

        asyncio.run(start(update, context))

        mock_post.assert_called_once_with("/users/persistent_register", {"telegram_id": str(update.effective_user.id)})
        assert "John" not in message.reply_text.call_args[0][0]

    @patch("server.telegram_bot.games.api_post")
    def test_a_failed_registration_says_so(self, mock_post):
        mock_post.side_effect = requests.ConnectionError("down")
        update, context, message = _make_update_and_context(first_name="X", args=[])
        update.effective_chat = Mock(type="private")

        asyncio.run(start(update, context))

        assert "The game server isn't answering right now" in message.reply_text.call_args[0][0]

    @patch("server.telegram_bot.games.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_players_escapes_full_name_with_markdown_chars(self, mock_ctx_get, mock_games_get):
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE"}]}
        mock_games_get.return_value = [
            {"power": "FRANCE", "nickname": "Al_ice*", "is_active": True},
        ]
        update, context, message = _make_update_and_context()

        asyncio.run(players(update, context))

        text = message.reply_text.call_args[0][0]
        assert "Al\\_ice\\*" in text

    @patch("server.telegram_bot.games.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_players_in_an_anonymous_game_lists_powers_without_names(self, mock_ctx_get, mock_games_get):
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE"}]}

        def fake_get(path, *args, **kwargs):
            if path.endswith("/players"):
                return [
                    {"power": "FRANCE", "seated": True, "user_id": None, "nickname": None, "is_active": True},
                    {"power": "ITALY", "seated": False, "user_id": None, "nickname": None, "is_active": False},
                ]
            return {"dummy_powers": []}

        mock_games_get.side_effect = fake_get
        update, context, message = _make_update_and_context()

        asyncio.run(players(update, context))

        assert message.reply_text.call_args[0][0].splitlines()[2:] == [
            "⬜ *AUSTRIA* - open", "⬜ *ENGLAND* - open", "✅ *FRANCE* - taken", "⬜ *GERMANY* - open",
            "⬜ *ITALY* - open", "⬜ *RUSSIA* - open", "⬜ *TURKEY* - open",
        ]

    @patch("server.telegram_bot.games.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_players_shows_the_open_seat_and_who_has_no_nickname(self, mock_ctx_get, mock_games_get):
        """#238: six seats taken, two without a nickname. The open RUSSIA used to
        be left out (so the table looked full) and ENGLAND/AUSTRIA showed bare."""
        mock_ctx_get.return_value = {"games": [{"game_id": "2", "power": "ENGLAND"}]}
        nicknames = {"ENGLAND": None, "GERMANY": "teBo", "FRANCE": "Pawes", "ITALY": "Pansku",
                     "TURKEY": "KukaKumma", "AUSTRIA": None}

        def fake_get(path, *args, **kwargs):
            if path.endswith("/players"):
                return [{"power": p, "seated": True, "user_id": i, "is_active": True, "nickname": n}
                        for i, (p, n) in enumerate(nicknames.items(), start=1)]
            return {"dummy_powers": []}

        mock_games_get.side_effect = fake_get
        update, context, message = _make_update_and_context()

        asyncio.run(players(update, context))

        text = message.reply_text.call_args[0][0]
        assert "You have no nickname, so others see only ENGLAND. Set one with /nickname <name>" in text
        assert text.splitlines()[2:9] == [
            "✅ *AUSTRIA* - no nickname", "✅ *ENGLAND* - no nickname", "✅ *FRANCE* - Pawes",
            "✅ *GERMANY* - teBo", "✅ *ITALY* - Pansku", "⬜ *RUSSIA* - open", "✅ *TURKEY* - KukaKumma",
        ]

    @patch("server.telegram_bot.games.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_players_gives_no_nickname_hint_to_a_player_who_has_one(self, mock_ctx_get, mock_games_get):
        """#242: only the caller's own missing nickname earns the hint; another seat's does not."""
        mock_ctx_get.return_value = {"games": [{"game_id": "2", "power": "FRANCE"}]}

        def fake_get(path, *args, **kwargs):
            if path.endswith("/players"):
                return [{"power": "FRANCE", "seated": True, "user_id": 1, "is_active": True, "nickname": "Pawes"},
                        {"power": "ENGLAND", "seated": True, "user_id": 2, "is_active": True, "nickname": None}]
            return {"dummy_powers": []}

        mock_games_get.side_effect = fake_get
        update, context, message = _make_update_and_context()

        asyncio.run(players(update, context))

        text = message.reply_text.call_args[0][0]
        assert "ENGLAND* - no nickname" in text
        assert "/nickname" not in text

    @patch("server.telegram_bot.games.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_players_survives_reply_failure_instead_of_going_silent(self, mock_ctx_get, mock_games_get):
        """Before this fix, /players had no try/except around its final
        reply_text call at all -- a Markdown-breaking name made it do
        nothing, with no error shown either."""
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE"}]}
        mock_games_get.return_value = [
            {"power": "FRANCE", "is_active": True},
        ]
        update, context, message = _make_update_and_context()
        message.reply_text.side_effect = [TelegramError("boom"), None]

        asyncio.run(players(update, context))

        # Two attempts: the (failing) formatted listing, then a fallback
        # message -- /players no longer just does nothing.
        assert message.reply_text.call_count == 2

    # The seat check goes through fetch_user_games' own api_get; without this
    # the test reached the network unless an earlier test cached user 12345.
    @patch("server.telegram_bot.channel_commands._plays", return_value=True)
    @patch("server.telegram_bot.channel_commands.api_get")
    def test_channel_info_escapes_channel_name(self, mock_get, _mock_plays):
        from server.telegram_bot.channel_commands import channel_info

        mock_get.return_value = {
            "linked": True,
            "channel_id": "-100123",
            "channel_name": "War_Room*Alpha",
            "settings": {},
        }
        update, context, message = _make_update_and_context(args=["1"])

        asyncio.run(channel_info(update, context))

        text = message.reply_text.call_args[0][0]
        assert "War\\_Room\\*Alpha" in text


# ---------------------------------------------------------------------------
# E3c -- /messages sender attribution
# ---------------------------------------------------------------------------


class TestMessagesSenderAttribution:
    # The seat lookup goes through game_context's own api_get; without this
    # the test reached the network unless an earlier test cached user 12345.
    @patch("server.telegram_bot.messages.resolve_game_and_power", return_value=("1", "FRANCE"))
    @patch("server.telegram_bot.messages.api_get")
    def test_messages_shows_sender_power(self, mock_get, _mock_resolve):
        def side_effect(endpoint, *args, **kwargs):
            if "/messages" in endpoint:
                return {
                    "messages": [
                        {
                            "id": 1,
                            "sender_user_id": None,
                            "sender_power": "GERMANY",
                            "sender_name": None,
                            "recipient_power": "FRANCE",
                            "text": "Let's ally",
                            "timestamp": "2024-01-01T00:00:00",
                        }
                    ]
                }
            raise AssertionError(f"unexpected endpoint {endpoint}")

        mock_get.side_effect = side_effect
        update, context, message = _make_update_and_context(args=["1"])

        asyncio.run(messages(update, context))

        text = message.reply_text.call_args[0][0]
        assert "[1 Jan 00:00] GERMANY -> FRANCE: Let's ally" in text

    # The seat lookup goes through game_context's own api_get; without this
    # the test reached the network unless an earlier test cached user 12345.
    @patch("server.telegram_bot.messages.resolve_game_and_power", return_value=("1", "FRANCE"))
    @patch("server.telegram_bot.messages.api_get")
    def test_messages_says_unknown_for_a_sender_with_no_seat(self, mock_get, _mock_resolve):
        mock_get.return_value = {
            "messages": [
                {
                    "id": 1,
                    "sender_user_id": 42,
                    "sender_power": None,
                    "recipient_power": None,
                    "text": "hello all",
                    "timestamp": "2024-01-01T00:00:00",
                }
            ]
        }
        update, context, message = _make_update_and_context(args=["1"])

        asyncio.run(messages(update, context))

        text = message.reply_text.call_args[0][0]
        assert "[1 Jan 00:00] Unknown -> ALL: hello all" in text


# ---------------------------------------------------------------------------
# E3d -- /processturn outcome summary
# ---------------------------------------------------------------------------


class TestProcessTurnSummary:
    def test_run_process_turn_reports_dislodged_and_standoffs(self):
        send = AsyncMock()

        def api_get_side(endpoint, *a, **kw):
            assert endpoint == "/games/1/state"
            return {
                "phase": "F1901M",
                "status": "IN_PROGRESS",
                "dislodged": [
                    {
                        "unit": {"kind": "A", "power": "GERMANY", "location": "MUN"},
                        "attacker_origin": "TYR",
                        "retreats": ["BOH", "SIL"],
                    }
                ],
                "contested": ["BUR"],
            }

        with patch("server.telegram_bot.orders.api_post", return_value={"status": "ok"}), \
             patch("server.telegram_bot.orders.api_get", side_effect=api_get_side):
            asyncio.run(run_process_turn(send, "1"))

        text = send.call_args[0][0]
        assert "GERMANY" in text and "MUN" in text
        assert "BUR" in text
        assert "F1901M" in text


# ---------------------------------------------------------------------------
# E3e -- /processturn confirmation gate
# ---------------------------------------------------------------------------


class TestProcessTurnConfirmation:
    @patch("server.telegram_bot.orders.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_processturn_asks_confirmation_when_orders_missing(self, mock_ctx_get, mock_orders_get):
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE", "is_creator": True}]}
        mock_orders_get.return_value = {"submitted": ["FRANCE"], "missing": ["GERMANY", "ITALY"]}
        update, context, message = _make_update_and_context(args=["1"])

        asyncio.run(processturn(update, context))

        message.reply_text.assert_called_once()
        _, kwargs = message.reply_text.call_args
        text = message.reply_text.call_args[0][0]
        assert "GERMANY" in text and "ITALY" in text
        assert kwargs.get("reply_markup") is not None

    @patch("server.telegram_bot.orders.api_post")
    @patch("server.telegram_bot.orders.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_processturn_with_an_empty_seat_shows_the_refusal_without_a_confirm(
        self, mock_ctx_get, mock_orders_get, mock_post
    ):
        """BA6: a confirm would only lead to the API's 409; show that at once."""
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE", "is_creator": True}]}
        mock_orders_get.return_value = {"submitted": [], "missing": ["FRANCE"], "unseated": ["TURKEY"]}
        mock_post.side_effect = ApiError("1 power is unseated (TURKEY): seat players or mark them as dummies.")
        update, context, message = _make_update_and_context(args=["1"])

        asyncio.run(processturn(update, context))

        mock_post.assert_called_once_with("/games/1/process_turn", {"telegram_id": "12345"})
        message.reply_text.assert_called_once_with(
            "❌ Process turn error: 1 power is unseated (TURKEY): seat players or mark them as dummies."
        )

    @patch("server.telegram_bot.orders.api_post")
    @patch("server.telegram_bot.orders.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_processturn_proceeds_directly_when_nothing_missing(
        self, mock_ctx_get, mock_orders_get, mock_post
    ):
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE", "is_creator": True}]}

        def orders_get_side(endpoint, *a, **kw):
            if endpoint.endswith("/orders_status"):
                return {"submitted": ["FRANCE", "GERMANY"], "missing": []}
            if endpoint.endswith("/state"):
                return {"phase": "F1901M", "status": "IN_PROGRESS", "dislodged": [], "contested": []}
            if "/legal_orders/" in endpoint:
                return {"phase_type": "MOVEMENT", "units": [{"kind": "A", "location": "PAR"}]}
            raise AssertionError(endpoint)

        mock_orders_get.side_effect = orders_get_side
        mock_post.return_value = {"status": "ok"}
        update, context, message = _make_update_and_context(args=["1"])

        asyncio.run(processturn(update, context))

        mock_post.assert_called_once_with("/games/1/process_turn", {"telegram_id": "12345"})
        text = message.reply_text.call_args[0][0]
        assert text == (
            "✅ *Turn Processed!*\n📊 Now: Fall 1901 movement (F1901M)\n\n"
            "🎮 FRANCE owes orders for 1 unit."
        )

    @patch("server.telegram_bot.orders.api_post")
    @patch("server.telegram_bot.orders.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_processturn_sends_the_phase_it_read(self, mock_ctx_get, mock_get, mock_post):
        """DD6: with nothing missing the command still pins the status' phase."""
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE", "is_creator": True}]}
        mock_get.return_value = {"missing": [], "phase": "S1901M"}
        mock_post.return_value = {"status": "ok"}
        update, context, _message = _make_update_and_context(args=["1"])
        asyncio.run(processturn(update, context))
        assert mock_post.call_args[0] == (
            "/games/1/process_turn", {"telegram_id": "12345", "expected_phase_code": "S1901M"}
        )

    @patch("server.telegram_bot.orders.api_post")
    @patch("server.telegram_bot.orders.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_non_creator_is_told_what_moves_the_turn_on_instead_of_a_button(self, mock_ctx_get, mock_get, mock_post):
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE", "is_creator": False}]}

        def get(path, **_kw):
            if path.endswith("/orders_status"):
                return {"missing": ["GERMANY"], "phase": "S1901M", "auto_process": True}
            return {"deadline": None}

        mock_get.side_effect = get
        update, context, message = _make_update_and_context(args=["1"])
        asyncio.run(processturn(update, context))
        mock_post.assert_not_called()
        message.reply_text.assert_called_once_with(
            "Only the game's creator can end a turn early. Game 1's turn moves on "
            "as soon as every player has sent orders (still waiting on GERMANY)."
        )

    @patch("server.telegram_bot.orders.api_post")
    @patch("server.telegram_bot.orders.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_non_creator_with_no_autoprocess_and_no_deadline(self, mock_ctx_get, mock_get, mock_post):
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE"}]}
        mock_get.side_effect = lambda path, **_kw: {"missing": []} if path.endswith("/orders_status") else {"deadline": None}
        update, context, message = _make_update_and_context(args=["1"])
        asyncio.run(processturn(update, context))
        mock_post.assert_not_called()
        message.reply_text.assert_called_once_with(
            "Only the game's creator can end a turn early. Game 1's turn moves on "
            "when the game's creator processes it: it has no deadline and auto-processing is off."
        )

    @patch("server.telegram_bot.orders.api_get")
    @patch("server.telegram_bot.game_context.api_get")
    def test_non_creator_is_told_the_deadline(self, mock_ctx_get, mock_get):
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE"}]}
        mock_get.side_effect = lambda path, **_kw: (
            {"missing": [], "auto_process": True} if path.endswith("/orders_status")
            else {"deadline": "2030-01-02T14:00:00+00:00"}
        )
        update, context, message = _make_update_and_context(args=["1"])
        asyncio.run(processturn(update, context))
        text = message.reply_text.call_args[0][0]
        assert text.startswith(
            "Only the game's creator can end a turn early. Game 1's turn moves on as soon as every player "
            "has sent orders or when the deadline passes, 2030-01-02 14:00 UTC"
        )

    def test_phase_moved_409_shows_the_message_and_game_menu(self):
        resp = Mock(status_code=409, headers={"X-Error-Code": "phase_moved"})
        err = ApiError("Phase S1901M has already been processed: the game is now in F1901M.", response=resp)
        send = AsyncMock()
        with patch("server.telegram_bot.orders.api_post", side_effect=err):
            asyncio.run(run_process_turn(send, "1", "12345", "S1901M"))
        assert send.call_args[0][0] == "⚠️ Phase S1901M has already been processed: the game is now in F1901M."
        button = send.call_args[1]["reply_markup"].inline_keyboard[0][0]
        assert (button.text, button.callback_data) == ("⬅️ Game menu", "g|1|hub")

    def test_button_callback_ptforce_runs_process_turn(self):
        query = Mock()
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.data = "ptforce|1"
        query.from_user = Mock(id=12345)
        update = Mock()
        update.callback_query = query
        context = Mock()

        def api_get_side(endpoint, *a, **kw):
            return {"phase": "F1901M", "status": "IN_PROGRESS", "dislodged": [], "contested": []}

        with patch("server.telegram_bot.orders.api_post", return_value={"status": "ok"}) as post, \
             patch("server.telegram_bot.orders.api_get", side_effect=api_get_side):
            asyncio.run(bot_app.button_callback(update, context))

        text = query.edit_message_text.call_args[0][0]
        assert "Turn Processed" in text
        # A button sent before DD2 carries no phase, so none is pinned.
        assert post.call_args[0] == ("/games/1/process_turn", {"telegram_id": "12345"})

    def test_button_callback_ptforce_sends_the_pinned_phase(self):
        """DD2: the phase in the button reaches the API as expected_phase_code."""
        query = Mock()
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.data = "ptforce|1|S1901M"
        query.from_user = Mock(id=12345)
        update = Mock()
        update.callback_query = query
        refused = ApiError(
            "Phase S1901M has already been processed: the game is now in F1901M. "
            "Nothing was processed; check the new board."
        )
        with patch("server.telegram_bot.orders.api_post", side_effect=refused) as post:
            asyncio.run(bot_app.button_callback(update, Mock()))
        assert post.call_args[0] == (
            "/games/1/process_turn", {"telegram_id": "12345", "expected_phase_code": "S1901M"}
        )
        assert query.edit_message_text.call_args[0][0] == (
            "❌ Process turn error: Phase S1901M has already been processed: the game is now in F1901M. "
            "Nothing was processed; check the new board."
        )

    def test_button_callback_ptcancel_does_not_process(self):
        query = Mock()
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.data = "ptcancel|1"
        query.from_user = Mock(id=12345)
        update = Mock()
        update.callback_query = query
        context = Mock()

        with patch("server.telegram_bot.orders.api_post") as mock_post:
            asyncio.run(bot_app.button_callback(update, context))
            mock_post.assert_not_called()

        text = query.edit_message_text.call_args[0][0]
        assert "cancelled" in text.lower()


# ---------------------------------------------------------------------------
# E3f -- registered command list
# ---------------------------------------------------------------------------


class TestBotCommandRegistration:
    def test_bot_commands_includes_draw_and_nodraw(self):
        names = {c.command for c in bot_app.BOT_COMMANDS}
        assert "draw" in names
        assert "nodraw" in names

    def test_bot_commands_is_curated_not_a_dump_of_everything(self):
        # 42 handlers are registered in main(); the "/" menu should be a
        # curated subset, not all of them (e.g. aliases/admin/debug skipped,
        # and one-off setup commands like /dummy and /autoprocess live in /help).
        assert 0 < len(bot_app.BOT_COMMANDS) < 42
        names = {c.command for c in bot_app.BOT_COMMANDS}
        assert "debug" not in names
        assert "dummy" not in names and "autoprocess" not in names

    def test_post_init_registers_commands_with_telegram(self):
        mock_app = Mock()
        mock_app.bot.set_my_commands = AsyncMock()

        asyncio.run(bot_app._post_init(mock_app))

        mock_app.bot.set_my_commands.assert_any_call(bot_app.BOT_COMMANDS)
        mock_app.bot.set_my_commands.assert_any_call(bot_app.GROUP_BOT_COMMANDS, scope=ANY)


# ---------------------------------------------------------------------------
# E3g -- /order matches docs; /join <game_id> shows a power menu
# ---------------------------------------------------------------------------


class TestOrderMatchesDocs:
    @patch("server.telegram_bot.orders.api_post_reliable")
    @patch("server.telegram_bot.game_context.api_get")
    def test_order_accepts_leading_game_id_and_semicolons(self, mock_ctx_get, mock_post):
        mock_ctx_get.return_value = {
            "games": [
                {"game_id": "1", "power": "FRANCE"},
                {"game_id": "2", "power": "GERMANY"},
            ]
        }
        mock_post.return_value = delivered({
            "results": [
                {"success": True, "order": "A BER - SIL"},
                {"success": True, "order": "A MUN S A BER - SIL"},
            ]
        })
        update, context, message = _make_update_and_context(
            args=["2", "A", "BER", "-", "SIL;", "A", "MUN", "S", "A", "BER", "-", "SIL"]
        )

        asyncio.run(order(update, context))

        mock_post.assert_called_once()
        payload = mock_post.call_args[0][1]
        assert payload["game_id"] == "2"
        assert payload["power"] == "GERMANY"
        assert payload["orders"] == ["A BER - SIL", "A MUN S A BER - SIL"]

    @patch("server.telegram_bot.orders.api_post_reliable")
    @patch("server.telegram_bot.game_context.api_get")
    def test_order_without_game_id_still_autodetects(self, mock_ctx_get, mock_post):
        mock_ctx_get.return_value = {"games": [{"game_id": "1", "power": "FRANCE"}]}
        mock_post.return_value = delivered({"results": [{"success": True, "order": "A PAR H"}]})
        update, context, message = _make_update_and_context(args=["A", "PAR", "H"])

        asyncio.run(order(update, context))

        payload = mock_post.call_args[0][1]
        assert payload["game_id"] == "1"
        assert payload["orders"] == ["A PAR H"]

    @patch("server.telegram_bot.games.api_get")
    def test_join_single_arg_shows_power_selection_menu(self, mock_get):
        def side_effect(endpoint, *a, **kw):
            if endpoint.endswith("/state"):
                return {"phase": "S1901M"}
            if endpoint.endswith("/players"):
                return [{"power": "FRANCE"}]
            raise AssertionError(endpoint)

        mock_get.side_effect = side_effect
        update, context, message = _make_update_and_context(args=["1"])

        asyncio.run(join(update, context))

        _, kwargs = message.reply_text.call_args
        text = message.reply_text.call_args[0][0]
        assert "Select Power" in text
        assert kwargs.get("reply_markup") is not None

    @patch("server.telegram_bot.games.api_post")
    def test_join_two_args_still_joins_directly(self, mock_post):
        mock_post.return_value = {"status": "ok"}
        update, context, message = _make_update_and_context(args=["1", "FRANCE"])

        asyncio.run(join(update, context))

        assert mock_post.call_args[0][0] == "/games/1/join"  # after registering
        text = message.reply_text.call_args[0][0]
        assert "You joined game 1 as FRANCE" in text


def test_seat_lines_mark_a_power_that_is_out() -> None:
    from server.telegram_bot.games import seat_lines

    lines = seat_lines([{"power": "FRANCE", "seated": True, "is_active": True, "out": True, "nickname": "Al"}], [])
    assert "🏳️ *FRANCE* - out (conceded or eliminated)" in lines
    assert "✅ *FRANCE* - Al" not in lines


@pytest.mark.parametrize(
    ("winners", "line"),
    [
        (["FRANCE", "ENGLAND"], "Game ended in a draw shared by France, England"),
        (["FRANCE"], "Game ended: won by France"),
        ([], "Game ended with no winner"),
    ],
)
def test_process_turn_game_end_wording_matches_the_outcome(winners: list[str], line: str) -> None:
    send = AsyncMock()
    state = {"phase": "F1910M", "status": "COMPLETED", "winners": winners, "dislodged": [], "contested": []}
    with patch("server.telegram_bot.orders.api_post", return_value={"status": "ok"}), \
         patch("server.telegram_bot.orders.api_get", return_value=state):
        asyncio.run(run_process_turn(send, "1"))
    assert f"\n🏁 *Game Complete!*\n{line}\n" in send.call_args[0][0]
