"""The game menu (hub.py), the current game, and notification buttons.

Driven through the real callback router (``app.button_callback``) and command
handlers; every HTTP call is mocked.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import requests

from server.telegram_bot import app as bot_app
from server.telegram_bot import hub
from server.telegram_bot.game_context import GameContextError, resolve_game_and_power, set_current_game
from server.telegram_bot.games import AWAITING, start, status_text
from server.telegram_bot.notifications import _send_outbox_item

pytestmark = pytest.mark.unit

TWO_GAMES = {"games": [
    {"game_id": "3", "power": "GERMANY", "is_creator": False},
    {"game_id": "5", "power": "FRANCE", "is_creator": True},
]}
STATE = {"phase": "S1901M", "phase_type": "MOVEMENT", "year": 1901, "season": "Spring", "status": "ACTIVE"}


def _press(data: str, context: Mock | None = None, message_text: str | None = "menu") -> tuple[Mock, Mock]:
    query = Mock()
    query.data = data
    query.answer = AsyncMock()
    query.from_user = Mock(id=555)
    query.edit_message_text = AsyncMock()
    query.message = Mock(text=message_text)
    query.message.reply_text = AsyncMock()
    query.message.reply_photo = AsyncMock()
    update = Mock()
    update.callback_query = query
    context = context or Mock(user_data={})
    asyncio.run(bot_app.button_callback(update, context))
    return query, context


def _hub_api_get(path: str, **_kw):
    if path.endswith("/state"):
        return STATE
    if path.endswith("/orders_status"):
        return {"submitted": [], "missing": ["FRANCE"], "auto_process": True, "waiting": []}
    if path.endswith("/deadline"):
        return {"deadline": None}
    if path.endswith("/players"):
        return []
    if path.endswith("/draw_vote_status"):
        return {"votes": [], "required": []}
    if "/legal_orders/" in path:
        return {"phase_type": "MOVEMENT", "units": [{"kind": "A", "location": "PAR"}]}
    raise AssertionError(path)


@pytest.fixture
def two_games():
    with patch("server.telegram_bot.game_context.api_get", return_value=TWO_GAMES):
        yield


def _buttons(markup) -> list[tuple[str, str]]:
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


class TestCurrentGame:
    def test_two_games_and_no_current_game_asks_which(self, two_games) -> None:
        with pytest.raises(GameContextError) as e:
            resolve_game_and_power("555")
        assert "/game <id>" in e.value.message

    def test_naming_a_game_makes_it_current(self, two_games) -> None:
        assert resolve_game_and_power("555", "5") == ("5", "FRANCE")
        assert resolve_game_and_power("555") == ("5", "FRANCE")

    def test_a_current_game_you_left_is_ignored(self, two_games) -> None:
        set_current_game("555", "99")
        with pytest.raises(GameContextError):
            resolve_game_and_power("555")


class TestGameMenu:
    def test_opening_it_shows_status_and_every_action(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get", side_effect=_hub_api_get), \
             patch("server.telegram_bot.games.api_get", side_effect=_hub_api_get):
            query, _ = _press("g|3|hub")
        text, kwargs = query.edit_message_text.call_args[0][0], query.edit_message_text.call_args[1]
        assert "Game 3 · GERMANY" in text and "Waiting on" in text
        datas = [d for _t, d in _buttons(kwargs["reply_markup"])]
        for action in ("all", "one", "view", "map", "msgs", "dl", "nr"):
            assert f"g|3|{action}" in datas
        assert "g|3|pt" not in datas  # only the game's creator may process early
        assert resolve_game_and_power("555") == ("3", "GERMANY")  # and it is now current

    def test_the_creator_gets_process_turn_now(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get", side_effect=_hub_api_get), \
             patch("server.telegram_bot.games.api_get", side_effect=_hub_api_get):
            query, _ = _press("g|5|hub")
        assert "g|5|pt" in [d for _t, d in _buttons(query.edit_message_text.call_args[1]["reply_markup"])]

    def test_a_notification_button_answers_in_a_new_message(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get", side_effect=_hub_api_get), \
             patch("server.telegram_bot.games.api_get", side_effect=_hub_api_get):
            query, _ = _press("g|3|hub|n")
        query.edit_message_text.assert_not_called()  # the notification stays as it was
        assert "Game 3 · GERMANY" in query.message.reply_text.call_args[0][0]

    def test_a_button_under_the_map_photo_answers_in_a_new_message(self, two_games) -> None:
        # A photo has no text, and editing it raised "There is no text in the message to edit".
        with patch("server.telegram_bot.hub.api_get", side_effect=_hub_api_get), \
             patch("server.telegram_bot.games.api_get", side_effect=_hub_api_get):
            query, _ = _press("g|3|hub", message_text=None)
        query.edit_message_text.assert_not_called()
        assert "Game 3 · GERMANY" in query.message.reply_text.call_args[0][0]

    def test_enter_orders_starts_the_walk_for_that_game(self, two_games) -> None:
        legal = {
            "phase": "S1901M", "phase_type": "MOVEMENT",
            "units": [{"kind": "A", "location": "BER"}],
            "orders_by_unit": {"A BER": ["A BER H", "A BER - KIE"]},
        }
        with patch("server.telegram_bot.orders.api_get", return_value=legal):
            query, context = _press("g|3|all")
        assert "Unit 1/1" in query.edit_message_text.call_args[0][0]
        assert context.user_data["order_walk"]["3"]["power"] == "GERMANY"

    def test_an_old_orders_menu_button_opens_the_game_menu(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get", side_effect=_hub_api_get), \
             patch("server.telegram_bot.games.api_get", side_effect=_hub_api_get):
            query, _ = _press("orders_menu_3_GERMANY")
        assert "Game 3 · GERMANY" in query.edit_message_text.call_args[0][0]


class TestWritingAMessage:
    def test_tap_a_power_then_just_type(self, two_games) -> None:
        players = [{"power": "FRANCE", "seated": True, "out": False}]
        with patch("server.telegram_bot.hub.api_get", return_value=players):
            _query, context = _press("g|3|msg|FRANCE")
        assert {k: v for k, v in context.user_data[AWAITING].items() if k != "at"} == {
            "kind": "compose", "game_id": "3", "recipient": "FRANCE"}

        update = Mock()
        update.effective_user = Mock(id=555)
        update.message = Mock(text="Lepanto?")
        update.message.reply_text = AsyncMock()
        delivered = SimpleNamespace(status="delivered", response={}, error=None)
        with patch("server.telegram_bot.messages.api_post_reliable", return_value=delivered) as post:
            assert asyncio.run(hub.handle_awaited_text(update, context)) is True
        endpoint, body = post.call_args[0][:2]
        assert endpoint == "/games/3/message" and body["recipient_power"] == "FRANCE" and body["text"] == "Lepanto?"
        assert update.message.reply_text.call_args[0][0] == 'Message sent to FRANCE in game 3: "Lepanto?"'
        assert AWAITING not in context.user_data

    def test_reply_to_a_power_that_is_out_says_so_instead_of_asking_for_text(self, two_games) -> None:
        players = [{"power": "FRANCE", "seated": True, "out": True}]
        with patch("server.telegram_bot.hub.api_get", return_value=players):
            query, context = _press("g|3|msg|FRANCE|n")
        assert AWAITING not in context.user_data
        assert query.message.reply_text.call_args[0][0] == (
            "France is out of game 3 and can no longer receive messages.")

    def test_compose_still_opens_when_the_players_list_is_unreachable(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get", side_effect=requests.ConnectionError("down")):
            _query, context = _press("g|3|msg|FRANCE")
        assert context.user_data[AWAITING]["recipient"] == "FRANCE"

    def test_everyone_is_a_broadcast(self, two_games) -> None:
        _query, context = _press("g|3|msg|ALL")
        update = Mock()
        update.effective_user = Mock(id=555)
        update.message = Mock(text="hello all")
        update.message.reply_text = AsyncMock()
        delivered = SimpleNamespace(status="delivered", response={}, error=None)
        with patch("server.telegram_bot.messages.api_post_reliable", return_value=delivered) as post:
            asyncio.run(hub.handle_awaited_text(update, context))
        assert post.call_args[0][0] == "/games/3/broadcast"
        assert "anonymous" not in post.call_args[0][1]

    def test_rumour_is_an_anonymous_broadcast(self, two_games) -> None:
        query, context = _press("g|3|msg|RUMOUR")
        assert query.edit_message_text.call_args[0][0] == (
            "✏️ Type your message to everyone, as an anonymous rumour (game 3) and send it. /cancel to stop."
        )
        update = Mock()
        update.effective_user = Mock(id=555)
        update.message = Mock(text="Italy will stab")
        update.message.reply_text = AsyncMock()
        delivered = SimpleNamespace(status="delivered", response={}, error=None)
        with patch("server.telegram_bot.messages.api_post_reliable", return_value=delivered) as post:
            asyncio.run(hub.handle_awaited_text(update, context))
        endpoint, body = post.call_args[0][:2]
        assert (endpoint, body) == ("/games/3/broadcast", {"telegram_id": "555", "text": "Italy will stab", "anonymous": True})
        assert update.message.reply_text.call_args[0][0] == '🕵️ Rumour spread in game 3: nobody is told it came from you. "Italy will stab"'


def _typed(text: str) -> Mock:
    update = Mock(callback_query=None)
    update.effective_user = Mock(id=555)
    update.message = Mock(text=text)
    update.message.reply_text = AsyncMock()
    return update


class TestComposeExpiry:
    """EP1: an abandoned compose prompt must not swallow a later typed order."""

    def test_stale_compose_is_dropped_and_the_text_falls_through(self, two_games) -> None:
        _query, context = _press("g|3|msg|FRANCE")
        context.user_data[AWAITING]["at"] -= hub.COMPOSE_TTL_SECONDS + 1
        update = _typed("A PAR - BUR")
        with patch("server.telegram_bot.messages.api_post_reliable") as post:
            assert asyncio.run(hub.handle_awaited_text(update, context)) is False
        post.assert_not_called()
        assert AWAITING not in context.user_data

    def test_fresh_compose_still_takes_the_text(self, two_games) -> None:
        _query, context = _press("g|3|msg|FRANCE")
        delivered = SimpleNamespace(status="delivered", response={}, error=None)
        with patch("server.telegram_bot.messages.api_post_reliable", return_value=delivered) as post:
            assert asyncio.run(hub.handle_awaited_text(_typed("hi"), context)) is True
        post.assert_called_once()

    def test_another_menu_button_abandons_it(self, two_games) -> None:
        _query, context = _press("g|3|msg|FRANCE")
        with patch("server.telegram_bot.hub.api_get", side_effect=_hub_api_get):
            _press("g|3|map", context)
        assert AWAITING not in context.user_data

    def test_a_command_or_foreign_button_abandons_it(self) -> None:
        for update in (_typed("/orders"), _typed("/order@bot A PAR - BUR")):
            context = Mock(user_data={AWAITING: {"kind": "compose", "game_id": "3", "recipient": "ALL", "at": 0}})
            asyncio.run(hub.clear_compose_on_other_input(update, context))
            assert AWAITING not in context.user_data
        update = Mock(callback_query=Mock(data="walk|x"))
        context = Mock(user_data={AWAITING: {"kind": "compose", "game_id": "3", "recipient": "ALL", "at": 0}})
        asyncio.run(hub.clear_compose_on_other_input(update, context))
        assert AWAITING not in context.user_data

    def test_cancel_command_and_other_awaited_text_are_left_for_their_handlers(self) -> None:
        context = Mock(user_data={AWAITING: {"kind": "compose", "game_id": "3", "recipient": "ALL", "at": 0}})
        asyncio.run(hub.clear_compose_on_other_input(_typed("/cancel"), context))
        assert AWAITING in context.user_data
        context = Mock(user_data={AWAITING: {"kind": "join_password", "game_id": "3", "power": "FRANCE"}})
        asyncio.run(hub.clear_compose_on_other_input(_typed("/orders"), context))
        assert AWAITING in context.user_data

    def test_compose_prompt_has_cancel_and_menu_buttons(self, two_games) -> None:
        query, _ = _press("g|3|msg|FRANCE")
        markup = query.edit_message_text.call_args[1]["reply_markup"]
        assert _buttons(markup) == [("❌ Cancel", "g|3|msgs"), ("🎮 Game menu", "g|3|hub")]

    def test_cancel_button_returns_to_messages_and_clears(self, two_games) -> None:
        _query, context = _press("g|3|msg|FRANCE")
        with patch("server.telegram_bot.hub.api_get", return_value=[]), \
                patch("server.telegram_bot.hub.recent_messages_text", return_value="none"):
            query, _ = _press("g|3|msgs", context)
        assert AWAITING not in context.user_data
        assert query.edit_message_text.call_args[0][0] == "none"

    def test_recipient_buttons_skip_powers_that_are_out(self, two_games) -> None:
        players = [
            {"power": "FRANCE", "seated": True, "out": False},
            {"power": "ITALY", "seated": True, "out": True},
            {"power": "GERMANY", "seated": True, "out": False},
        ]
        def get(path, **_kw):
            return players if path.endswith("/players") else STATE
        with patch("server.telegram_bot.hub.api_get", side_effect=get), \
                patch("server.telegram_bot.hub.recent_messages_text", return_value="none"):
            query, _ = _press("g|3|msgs")
        datas = [d for _t, d in _buttons(query.edit_message_text.call_args[1]["reply_markup"])]
        assert "g|3|msg|FRANCE" in datas and "g|3|msg|ITALY" not in datas

    def test_reply_button_on_a_dm_answers_in_a_new_message(self, two_games) -> None:
        query, context = _press("g|3|msg|FRANCE|n")
        assert context.user_data[AWAITING]["recipient"] == "FRANCE"
        query.edit_message_text.assert_not_called()
        assert query.message.reply_text.call_args[0][0].startswith("✏️ Type your message to FRANCE")


class TestDeadlineButtons:
    def test_no_proposal_offers_lengths_to_vote_on(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get", return_value={"deadline": None}):
            query, _ = _press("g|3|dl")
        datas = [d for _t, d in _buttons(query.edit_message_text.call_args[1]["reply_markup"])]
        assert {"g|3|dlp|12", "g|3|dlp|24", "g|3|dlp|48"} <= set(datas)
        text = query.edit_message_text.call_args[0][0]
        # DV2: the menu says what /deadline does too: one player's command sets it at once.
        assert text.endswith(
            "Propose a new deadline; it applies when a majority of players agree "
            "(`/deadline <id> <hours>` sets one at once):"
        )

    def test_proposing_posts_the_hours(self, two_games) -> None:
        pending = {"proposed_by": "GERMANY", "value_hours": 24.0, "yes_votes": ["GERMANY"],
                   "no_votes": [], "needed_for_majority": 2}
        with patch("server.telegram_bot.games.api_post", return_value=pending) as post:
            _press("g|3|dlp|24")
        endpoint, body = post.call_args[0]
        assert endpoint == "/games/3/deadline/propose" and body["hours"] == 24.0 and body["power"] == "GERMANY"

    def test_a_pending_proposal_offers_a_vote(self, two_games) -> None:
        proposal = {"proposed_by": "FRANCE", "value_hours": 12.0, "yes_votes": ["FRANCE"],
                    "no_votes": [], "needed_for_majority": 2}
        with patch("server.telegram_bot.hub.api_get", return_value={"deadline": None, "pending_proposal": proposal}):
            query, _ = _press("g|3|dl")
        datas = [d for _t, d in _buttons(query.edit_message_text.call_args[1]["reply_markup"])]
        assert "g|3|dlv|yes" in datas and "g|3|dlw" not in datas


class TestFindAGame:
    def test_lists_only_games_you_could_join(self) -> None:
        listing = {"games": [
            {"id": 1, "status": "active", "player_count": 2, "max_players": 7},
            {"id": 3, "status": "active", "player_count": 2, "max_players": 7},  # already mine
            {"id": 4, "status": "active", "player_count": 7, "max_players": 7},  # full
            {"id": 6, "status": "active", "player_count": 1, "max_players": 1, "map_name": "demo"},
            {"id": 8, "status": "completed", "player_count": 2, "max_players": 7},
            {"id": 9, "status": "active", "player_count": 1, "max_players": 7, "private": True},
            {"id": 10, "status": "active", "player_count": 1, "max_players": 7, "random_powers": True},
        ]}
        with patch("server.telegram_bot.hub.api_get", return_value=listing), \
             patch("server.telegram_bot.game_context.api_get", return_value=TWO_GAMES):
            query, _ = _press("find_game")
        buttons = _buttons(query.edit_message_text.call_args[1]["reply_markup"])
        games = [d for _t, d in buttons if d.startswith("select_game_")]
        assert games == ["select_game_1", "select_game_9", "select_game_10"]
        assert any(t.startswith("🔒") for t, d in buttons if d == "select_game_9")
        assert dict((d, t) for t, d in buttons)["select_game_10"] == "🎲 Game 10 · 1/7 players"
        assert ("⏳ Queue for the next new game", "join_waiting_list") in buttons


def test_start_registers_the_player_and_shows_three_keys() -> None:
    update = Mock()
    update.effective_user = Mock(id=555, first_name="Pat", last_name=None, username="pat")
    update.message.reply_text = AsyncMock()
    with patch("server.telegram_bot.games.api_post", return_value={"status": "ok"}) as post:
        asyncio.run(start(update, Mock()))
    assert post.call_args[0][0] == "/users/persistent_register"
    keyboard = update.message.reply_text.call_args[1]["reply_markup"].keyboard
    assert [b.text for row in keyboard for b in row] == ["🎮 My games", "🎲 Find a game", "ℹ️ Help"]


def test_start_still_shows_the_menu_when_the_server_is_down() -> None:
    update = Mock()
    update.effective_user = Mock(id=555, first_name="Pat", last_name=None, username="pat")
    update.message.reply_text = AsyncMock()
    with patch("server.telegram_bot.games.api_post", side_effect=requests.ConnectionError("down")):
        asyncio.run(start(update, Mock(args=[])))
    text = update.message.reply_text.call_args[0][0]
    assert "isn't answering" in text
    assert update.message.reply_text.call_args[1]["reply_markup"] is not None


def test_a_dm_with_buttons_is_sent_with_them() -> None:
    bot = Mock()
    bot.send_message = AsyncMock()
    item = {"id": 1, "kind": "dm", "message": "The turn has been processed for game 3.",
            "created_at": None,
            "payload": {"buttons": [[{"text": "📝 Enter orders", "callback_data": "g|3|all|n"}]]}}
    asyncio.run(_send_outbox_item(bot, 555, item))
    markup = bot.send_message.call_args[1]["reply_markup"]
    assert _buttons(markup) == [("📝 Enter orders", "g|3|all|n")]


class TestGamesList:
    def _games(self, listed: list[dict]) -> Mock:
        update = Mock()
        update.effective_user = Mock(id=555)
        update.message.reply_text = AsyncMock()
        update.callback_query = None
        with patch("server.telegram_bot.game_context.api_get", return_value={"games": listed}), \
             patch("server.telegram_bot.hub.api_get", side_effect=_hub_api_get), \
             patch("server.telegram_bot.games.api_get", side_effect=_hub_api_get):
            asyncio.run(hub.games(update, Mock(args=[])))
        return update.message.reply_text

    def test_no_games_points_to_finding_one(self) -> None:
        reply = self._games([])
        assert reply.call_args[0][0].startswith("🎮 *You're not in any games yet.*")
        assert _buttons(reply.call_args[1]["reply_markup"]) == [("🎲 Find a game", "find_game")]

    def test_a_single_game_opens_straight_into_its_menu(self) -> None:
        reply = self._games([{"game_id": "3", "power": "GERMANY"}])
        assert "Game 3 · GERMANY" in reply.call_args[0][0]

    def test_several_games_are_listed_with_the_current_one_starred(self) -> None:
        set_current_game("555", "5")
        reply = self._games(TWO_GAMES["games"])
        assert _buttons(reply.call_args[1]["reply_markup"]) == [
            ("Game 3 · GERMANY", "g|3|hub"), ("⭐ Game 5 · FRANCE", "g|5|hub"), ("🎲 Find another game", "find_game"),
        ]


class TestMenuActions:
    def test_a_finished_game_offers_only_what_still_makes_sense(self, two_games) -> None:
        def ended(path: str, **kw):
            return {**STATE, "status": "COMPLETED"} if path.endswith("/state") else _hub_api_get(path, **kw)
        with patch("server.telegram_bot.hub.api_get", side_effect=ended), \
             patch("server.telegram_bot.games.api_get", side_effect=ended):
            query, _ = _press("g|3|hub")
        assert [d for _t, d in _buttons(query.edit_message_text.call_args[1]["reply_markup"])] == [
            "g|3|map", "g|3|hist", "g|3|msgs", "my_games",
        ]

    def test_a_player_who_asked_to_wait_gets_the_ready_key(self, two_games) -> None:
        def waiting(path: str, **kw):
            if path.endswith("/orders_status"):
                return {"submitted": [], "missing": [], "auto_process": True, "waiting": ["GERMANY"]}
            return _hub_api_get(path, **kw)
        with patch("server.telegram_bot.hub.api_get", side_effect=waiting), \
             patch("server.telegram_bot.games.api_get", side_effect=waiting):
            query, _ = _press("g|3|hub")
        datas = [d for _t, d in _buttons(query.edit_message_text.call_args[1]["reply_markup"])]
        assert "g|3|rd" in datas and "g|3|nr" not in datas

    def test_clearing_asks_first_then_clears_this_power(self, two_games) -> None:
        query, _ = _press("g|3|clr")
        assert ("🗑 Yes, clear them", "g|3|clrok") in _buttons(query.edit_message_text.call_args[1]["reply_markup"])
        done = SimpleNamespace(status="delivered", response={}, error=None)
        with patch("server.telegram_bot.hub.api_post_reliable", return_value=done) as post:
            query, _ = _press("g|3|clrok")
        assert post.call_args[0] == ("/games/3/orders/GERMANY/clear", {"telegram_id": "555"})
        assert query.edit_message_text.call_args[0][0] == "🗑 Your orders in game 3 for this turn have been cleared."

    def test_the_map_arrives_as_a_photo_with_next_steps(self, two_games) -> None:
        legal = {"phase": "S1901R", "phase_type": "RETREAT", "units": [{"kind": "A", "location": "MAR"}],
                 "orders_by_unit": {"A MAR": ["A MAR R BUR", "D A MAR"]}}
        with patch("server.telegram_bot.hub.api_get_bytes", return_value=b"\x89PNG") as get, \
             patch("server.telegram_bot.hub.api_get", return_value=legal) as legal_get:
            query, _ = _press("g|3|map")
        get.assert_called_once_with("/games/3/map")
        legal_get.assert_called_once_with("/games/3/legal_orders/GERMANY")
        kwargs = query.message.reply_photo.call_args[1]
        assert kwargs["photo"].read() == b"\x89PNG" and kwargs["caption"] == "🗺 Game 3 — Spring 1901 retreats"
        assert _buttons(kwargs["reply_markup"]) == [("📝 Enter orders", "g|3|all"), ("🎮 Game menu", "g|3|hub")]

    def test_no_enter_orders_button_when_nothing_to_order(self, two_games) -> None:
        legal = {"phase": "S1901R", "phase_type": "RETREAT", "units": [{"kind": "A", "location": "MAR"}],
                 "orders_by_unit": {"A MAR": ["D A MAR"]}}
        with patch("server.telegram_bot.hub.api_get_bytes", return_value=b"x"), \
             patch("server.telegram_bot.hub.api_get", return_value=legal):
            query, _ = _press("g|3|map")
        assert _buttons(query.message.reply_photo.call_args[1]["reply_markup"]) == [("🎮 Game menu", "g|3|hub")]

    def test_map_without_legal_orders_keeps_plain_caption_and_button(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get_bytes", return_value=b"x"), \
             patch("server.telegram_bot.hub.api_get", side_effect=requests.ConnectionError("down")):
            query, _ = _press("g|3|map")
        kwargs = query.message.reply_photo.call_args[1]
        assert kwargs["caption"] == "🗺 Game 3"
        assert _buttons(kwargs["reply_markup"]) == [("📝 Enter orders", "g|3|all"), ("🎮 Game menu", "g|3|hub")]

    def test_a_map_that_cannot_be_drawn_says_so(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get_bytes", side_effect=requests.ConnectionError("down")):
            query, _ = _press("g|3|map")
        query.message.reply_photo.assert_not_called()
        assert query.message.reply_text.call_args[0][0].startswith("❌ Could not draw the map for game 3")

    def test_messages_offer_a_key_per_other_seated_player(self, two_games) -> None:
        players = [{"power": "GERMANY", "user_id": 1}, {"power": "FRANCE", "user_id": 2},
                   {"power": "ITALY", "user_id": None}, {"power": "AUSTRIA", "user_id": 3}]
        with patch("server.telegram_bot.hub.api_get", side_effect=lambda path, **_kw: STATE if path.endswith("/state") else players), \
             patch("server.telegram_bot.hub.recent_messages_text", return_value="No messages in game 3 yet."):
            query, _ = _press("g|3|msgs")
        assert _buttons(query.edit_message_text.call_args[1]["reply_markup"]) == [
            ("✉️ Austria", "g|3|msg|AUSTRIA"), ("✉️ France", "g|3|msg|FRANCE"),
            ("📣 Everyone", "g|3|msg|ALL"), ("🕵️ Rumour (anonymous)", "g|3|msg|RUMOUR"), ("⬅️ Game menu", "g|3|hub"),
        ]  # not yourself (GERMANY), not an empty seat (ITALY)

    def test_messages_in_an_anonymous_game_offer_the_seated_powers(self, two_games) -> None:
        # An anonymous game sends no user ids, only whether each seat is held.
        players = [{"power": "GERMANY", "user_id": None, "seated": True},
                   {"power": "FRANCE", "user_id": None, "seated": True},
                   {"power": "ITALY", "user_id": None, "seated": False}]
        with patch("server.telegram_bot.hub.api_get", side_effect=lambda path, **_kw: STATE if path.endswith("/state") else players), \
             patch("server.telegram_bot.hub.recent_messages_text", return_value="No messages in game 3 yet."):
            query, _ = _press("g|3|msgs")
        assert _buttons(query.edit_message_text.call_args[1]["reply_markup"]) == [
            ("✉️ France", "g|3|msg|FRANCE"), ("📣 Everyone", "g|3|msg|ALL"), ("🕵️ Rumour (anonymous)", "g|3|msg|RUMOUR"), ("⬅️ Game menu", "g|3|hub"),
        ]

    def test_process_now_with_orders_missing_asks_for_confirmation(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get", return_value={"missing": ["ITALY", "TURKEY"], "phase": "S1901M"}), \
             patch("server.telegram_bot.hub.run_process_turn", new=AsyncMock()) as run:
            query, _ = _press("g|5|pt")
        run.assert_not_awaited()
        assert query.edit_message_text.call_args[0][0] == "⚠️ Still waiting on: ITALY, TURKEY. If you process now, their units will hold."
        # DD2: the button pins the phase the warning was about.
        assert ("✅ Process anyway", "ptforce|5|S1901M") in _buttons(query.edit_message_text.call_args[1]["reply_markup"])

    def test_process_now_with_a_wait_request_asks_for_confirmation(self, two_games) -> None:
        status = {"missing": [], "waiting": ["RUSSIA"], "phase": "S1901M"}
        with patch("server.telegram_bot.hub.api_get", return_value=status), \
             patch("server.telegram_bot.hub.run_process_turn", new=AsyncMock()) as run:
            query, _ = _press("g|5|pt")
        run.assert_not_awaited()
        assert query.edit_message_text.call_args[0][0] == "✋ RUSSIA asked to wait before the turn is processed. Process anyway?"
        assert ("✅ Process anyway", "ptforce|5|S1901M") in _buttons(query.edit_message_text.call_args[1]["reply_markup"])

    def test_process_now_with_an_empty_seat_skips_the_confirm(self, two_games) -> None:
        """BA6: the API refuses the turn anyway; the player reads that, not a confirm."""
        status = {"missing": ["ITALY"], "unseated": ["TURKEY"]}
        with patch("server.telegram_bot.hub.api_get", return_value=status), \
             patch("server.telegram_bot.hub.run_process_turn", new=AsyncMock()) as run:
            _press("g|5|pt")
        assert run.call_args[0][1:] == ("5", "555", None)

    def test_process_now_with_everything_in_runs_it(self, two_games) -> None:
        with patch("server.telegram_bot.hub.api_get", return_value={"missing": []}), \
             patch("server.telegram_bot.hub.run_process_turn", new=AsyncMock()) as run:
            _press("g|5|pt")
        assert run.call_args[0][1:] == ("5", "555", None)

    def test_process_now_button_carries_the_phase_and_sends_it(self, two_games) -> None:
        """DD6: the menu button pins the phase it was shown for."""
        with patch("server.telegram_bot.hub.api_get", return_value={"missing": [], "phase": "F1901M"}), \
             patch("server.telegram_bot.hub.run_process_turn", new=AsyncMock()) as run:
            _press("g|5|pt|S1901M")  # pressed after the phase moved on
        assert run.call_args[0][1:] == ("5", "555", "S1901M")

    def test_a_stale_process_button_skips_the_confirm_for_the_new_phase(self, two_games) -> None:
        """DD6: orders missing in the *new* phase must not turn a stale press into a confirm."""
        status = {"missing": ["ENGLAND"], "phase": "F1901M"}
        with patch("server.telegram_bot.hub.api_get", return_value=status), \
             patch("server.telegram_bot.hub.run_process_turn", new=AsyncMock()) as run:
            _press("g|5|pt|S1901M")
        assert run.call_args[0][1:] == ("5", "555", "S1901M")

    def test_a_game_you_are_not_in_is_refused_before_any_action(self, two_games) -> None:
        with patch("server.telegram_bot.hub.run_process_turn", new=AsyncMock()) as run:
            query, _ = _press("g|42|pt")
        run.assert_not_awaited()
        assert "42" in query.edit_message_text.call_args[0][0]


class TestStatusText:
    def test_nothing_to_do_is_its_own_line_not_submitted(self) -> None:
        """BA7: a power with nothing to order this phase is neither submitted nor
        waited on, and /status says so instead of "✅ Submitted"."""

        def api_get(path: str, **_kw):
            if path.endswith("/orders_status"):
                return {"submitted": ["GERMANY"], "missing": ["ITALY"], "nothing_to_do": ["ENGLAND", "FRANCE"]}
            return _hub_api_get(path)

        with patch("server.telegram_bot.games.api_get", side_effect=api_get):
            text = status_text("3", "GERMANY", "555")
        assert [line for line in text.splitlines() if line.startswith(("✅", "⏳", "💤"))] == [
            "✅ *Submitted:* GERMANY",
            "⏳ *Waiting on:* ITALY",
            "💤 *Nothing to order this phase:* ENGLAND, FRANCE",
        ]

    def test_adjustment_status_says_what_each_power_owes(self) -> None:
        """EL4: in winter /status names the builds or disbands each waited-on power owes."""

        def api_get(path: str, **_kw):
            if path.endswith("/orders_status"):
                return {"phase": "W1901A", "submitted": [], "missing": ["RUSSIA", "TURKEY"],
                        "owed": {"RUSSIA": {"build": 1}, "TURKEY": {"disband": 2}}}
            return _hub_api_get(path)

        with patch("server.telegram_bot.games.api_get", side_effect=api_get):
            text = status_text("3", "GERMANY", "555")
        assert "⏳ *Waiting on:* RUSSIA (1 build), TURKEY (2 disbands)" in text


@pytest.mark.parametrize("label", ["🎮 My games", "🎲 Find a game", "ℹ️ Help", "📋 My Orders", "🎯 Register"])
def test_a_keyboard_button_is_not_sent_as_the_awaited_message(two_games, label: str) -> None:
    from server.telegram_bot import ui

    _query, context = _press("g|3|msg|ALL")
    update = Mock()
    update.effective_user = Mock(id=555)
    update.message = Mock(text=label)
    update.message.reply_text = AsyncMock()
    with patch("server.telegram_bot.messages.api_post_reliable") as post, \
            patch.object(ui, "games", new=AsyncMock()) as g, patch.object(ui, "find_game", new=AsyncMock()) as f, \
            patch.object(ui, "show_help", new=AsyncMock()) as h:
        asyncio.run(ui.handle_menu_buttons(update, context))
    assert post.call_count == 0
    assert AWAITING not in context.user_data
    assert (g.await_count + f.await_count + h.await_count) == 1
