"""Tests for the rewritten ``telegram_bot/maps.py``.

The bot must never import or call ``rendering.map.Map`` -- every map image it
shows is fetched as PNG bytes from the API (``api_client.api_get_bytes``),
which does the SVG->PNG rendering server-side, so the bot image needs no
rendering stack and can never disagree with the API about the board.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

import requests

from server.telegram_bot.api_client import ApiError
from server.telegram_bot.maps import map_command, replay, send_default_map, send_game_map
from rendering.map import Map

pytestmark = pytest.mark.unit


def _make_message_update(args: list[str]):
    update = Mock()
    context = Mock()
    context.args = args

    message = Mock()
    message.reply_text = AsyncMock()
    message.reply_photo = AsyncMock()
    user = Mock()
    user.id = 12345

    update.effective_user = user
    update.message = message
    update.callback_query = None
    return update, context, message


@patch("server.telegram_bot.maps.api_get_bytes")
def test_send_game_map_fetches_bytes_from_api(mock_get_bytes):
    """``send_game_map`` fetches ``GET /games/{id}/map`` bytes and posts them --
    it never touches the renderer."""
    mock_get_bytes.return_value = b"fake-png-bytes"
    update, context, message = _make_message_update([])

    asyncio.run(send_game_map(update, context, "42"))

    mock_get_bytes.assert_called_once_with("/games/42/map")
    message.reply_photo.assert_called_once()
    kwargs = message.reply_photo.call_args.kwargs
    assert kwargs["photo"].read() == b"fake-png-bytes"


@patch("server.telegram_bot.maps.private_read_game", side_effect=lambda _user, game: game)
@patch("server.telegram_bot.maps.api_get_bytes")
def test_map_command_delegates_to_send_game_map(mock_get_bytes, _private_read_game):
    mock_get_bytes.return_value = b"fake-png-bytes"
    update, context, message = _make_message_update(["42"])

    asyncio.run(map_command(update, context))

    mock_get_bytes.assert_called_once_with("/games/42/map")
    message.reply_photo.assert_called_once()


@patch("server.telegram_bot.maps.api_get_bytes")
def test_map_command_with_no_game_says_so(mock_get_bytes):
    update, context, message = _make_message_update([])

    with patch("server.telegram_bot.game_context.api_get", return_value={"games": []}):
        asyncio.run(map_command(update, context))

    mock_get_bytes.assert_not_called()
    assert message.reply_text.call_args[0][0].startswith("❌ You're not in any games!")


@patch("server.telegram_bot.maps.private_read_game", side_effect=lambda _user, game: game)
@patch("server.telegram_bot.maps.api_get_bytes")
def test_replay_fetches_history_endpoint(mock_get_bytes, _private_read_game):
    """``/replay`` used to crash with ``'list' object has no attribute 'items'``
    because the renderer wanted ``{power: [...]}`` and the new view's ``units``
    is a list of dicts. Fetching bytes removes that conversion from the bot
    entirely -- the server does it in ``rendering.view_adapter``."""
    mock_get_bytes.return_value = b"fake-png-bytes"
    update, context, message = _make_message_update(["42", "3"])

    asyncio.run(replay(update, context))

    mock_get_bytes.assert_called_once_with("/games/42/map/history/3", headers_out={})
    message.reply_photo.assert_called_once()


@patch("server.telegram_bot.maps.api_get_bytes")
def test_replay_requires_two_args(mock_get_bytes):
    update, context, message = _make_message_update(["42"])

    asyncio.run(replay(update, context))

    mock_get_bytes.assert_not_called()
    message.reply_text.assert_called_once()
    assert "Usage" in message.reply_text.call_args[0][0]


@patch("server.telegram_bot.maps.api_get_bytes")
def test_send_default_map_fetches_bytes_from_api(mock_get_bytes):
    """``send_default_map`` (the "View Sample Map" button's target) fetches
    ``GET /maps/standard/preview.png`` bytes and posts them -- the server does
    the unit-less board rendering, not the bot."""
    mock_get_bytes.return_value = b"fake-png-bytes"
    update, context, message = _make_message_update([])

    asyncio.run(send_default_map(update, context))

    mock_get_bytes.assert_called_once_with("/maps/standard/preview.png")
    message.reply_photo.assert_called_once()
    kwargs = message.reply_photo.call_args.kwargs
    assert kwargs["photo"].read() == b"fake-png-bytes"


@patch("server.telegram_bot.maps.api_get_bytes")
def test_send_default_map_via_callback_query_replies_on_the_query_message(mock_get_bytes):
    """Invoked from the inline "View Sample Map" button, the map is posted as a
    new photo on the callback query's message rather than via ``update.message``
    (which is ``None`` on a pure callback update)."""
    mock_get_bytes.return_value = b"fake-png-bytes"
    update = Mock()
    context = Mock()
    query = Mock()
    query.message.reply_photo = AsyncMock()
    update.callback_query = query
    update.message = None

    asyncio.run(send_default_map(update, context))

    mock_get_bytes.assert_called_once_with("/maps/standard/preview.png")
    query.message.reply_photo.assert_called_once()


@patch("server.telegram_bot.maps.api_get_bytes")
def test_render_board_png_never_called_from_bot_for_a_game_map(mock_get_bytes):
    """The bot is a thin client over the HTTP API: rendering a map must never
    invoke ``rendering.map.Map.render_board_png`` from bot code -- all four
    PNG-producing paths (``/map``, ``/viewmap`` -> ``send_game_map``, ``/replay``,
    and the "View Sample Map" button -> ``send_default_map``) go through
    ``api_get_bytes`` instead."""
    mock_get_bytes.return_value = b"fake-png-bytes"

    with patch.object(Map, "render_board_png") as mock_render:
        asyncio.run(send_game_map(*_make_message_update([])[:2], "42"))
        update, context, _ = _make_message_update(["42"])
        asyncio.run(map_command(update, context))
        update, context, _ = _make_message_update(["42", "3"])
        asyncio.run(replay(update, context))
        update, context, _ = _make_message_update([])
        asyncio.run(send_default_map(update, context))

        mock_render.assert_not_called()


class TestPrivateChatsShowOnlyGamesTheCallerMaySee:
    """EU-M3: the bot reads with its secret, which the API trusts with every
    game, so ``/map <id>`` and ``/replay <id> <turn>`` in a private chat must
    keep a group or password game to its players, as the web does."""

    @staticmethod
    def _api(mine: list[str], private: bool = False, linked: bool = False, missing: bool = False):
        def fake(endpoint: str, *args: object, **kwargs: object) -> dict:
            if endpoint.startswith("/users/"):
                return {"games": [{"game_id": g, "power": "FRANCE"} for g in mine]}
            if missing:
                resp = requests.Response()
                resp.status_code = 404
                raise ApiError("Game not found", response=resp)
            if endpoint.endswith("/state"):
                return {"private": private}
            if endpoint.endswith("/channel/group"):
                return {"linked": linked}
            raise AssertionError(endpoint)

        return patch("server.telegram_bot.game_context.api_get", side_effect=fake)

    @pytest.mark.parametrize("kind", [{"private": True}, {"linked": True}, {"missing": True}])
    @patch("server.telegram_bot.maps.api_get_bytes")
    def test_a_group_password_or_missing_game_is_refused(self, mock_get_bytes, kind):
        for command, args in ((map_command, ["7"]), (replay, ["7", "1"])):
            update, context, message = _make_message_update(args)
            with self._api(mine=["3"], **kind):
                asyncio.run(command(update, context))
            mock_get_bytes.assert_not_called()
            message.reply_text.assert_called_once_with(
                "Game 7 not found, or it is private: only its players can see it."
            )

    @patch("server.telegram_bot.maps.api_get_bytes", return_value=b"png")
    def test_an_open_game_is_shown_to_anyone(self, mock_get_bytes):
        update, context, message = _make_message_update(["7"])
        with self._api(mine=[]):
            asyncio.run(map_command(update, context))
        mock_get_bytes.assert_called_once_with("/games/7/map")
        message.reply_photo.assert_called_once()

    @patch("server.telegram_bot.maps.api_get_bytes", return_value=b"png")
    def test_the_callers_own_private_game_is_shown_and_the_id_canonical(self, mock_get_bytes):
        update, context, message = _make_message_update(["007", "1"])
        with self._api(mine=["7"], private=True):
            asyncio.run(replay(update, context))
        mock_get_bytes.assert_called_once_with("/games/7/map/history/1", headers_out={})
        message.reply_photo.assert_called_once()

    @patch("server.telegram_bot.maps.api_get_bytes")
    def test_replay_in_a_group_shows_only_the_groups_game(self, mock_get_bytes):
        update, context, message = _make_message_update(["7", "1"])
        update.effective_chat = Mock(type="group", id=-100)
        with patch("server.telegram_bot.game_context.api_get", return_value={"linked": True, "game_id": 3}):
            asyncio.run(replay(update, context))
        mock_get_bytes.assert_not_called()
        assert message.reply_text.call_args[0][0].startswith("This group's game is Game 3")
