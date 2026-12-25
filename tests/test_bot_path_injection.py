"""EU-H1: text a player types must never steer which API route the bot calls.

Every bot request carries ``X-Bot-Secret``, which makes the API trust the
``telegram_id`` it names. Before the fix ``/map 5/map/orders?telegram_id=<victim>#``
made the bot fetch -- and send back -- another player's pending-orders map:
``requests`` collapses ``../``, ``?`` starts a query string and ``#`` cuts off the
bot's own suffix. ``api_client._url`` now refuses any endpoint that is not a plain
``/segment/segment`` path, and the commands that take a game id or turn check them.
"""
from __future__ import annotations

import asyncio
from typing import Any
from unittest import mock

import pytest

from server.telegram_bot import api_client, games as bot_games, maps
from server.telegram_bot.outbox import reset_outbox_for_tests

INJECTED = [
    "5/map/orders?telegram_id=999#",
    "../bot/outbox#",
    "5/messages?telegram_id=1&x=",
    "..",
    ".",
    "%2e%2e",
    "5%2Fmap",
    "5 6",
    "",
]


def _endpoint(game_id: str) -> str:
    return f"/games/{game_id}/map"


@pytest.mark.parametrize("game_id", INJECTED)
def test_url_refuses_an_endpoint_a_segment_could_rewrite(game_id: str) -> None:
    with pytest.raises(api_client.InvalidEndpointError) as err:
        api_client._url(_endpoint(game_id))
    assert str(err.value) == api_client.INVALID_ENDPOINT_MESSAGE


@pytest.mark.parametrize(
    "endpoint",
    ["/games/5/orders/FRANCE", "/maps/standard/preview.png", "/channels/-1001234/game",
     "/games/5/map/history/S1901M", "/bot/outbox/ack"],
)
def test_url_accepts_every_shape_the_bot_uses(endpoint: str) -> None:
    assert api_client._url(endpoint) == f"{api_client.API_URL}{endpoint}"


@pytest.mark.parametrize("endpoint", ["games/5", "/games/5?x=1", "/games//5", "/games/5/"])
def test_url_refuses_a_query_string_or_an_empty_segment(endpoint: str) -> None:
    with pytest.raises(api_client.InvalidEndpointError):
        api_client._url(endpoint)


def _no_network() -> Any:
    """Patch every transport ``api_client`` uses; the test asserts none is called."""
    return mock.patch.multiple(
        api_client.requests, get=mock.DEFAULT, post=mock.DEFAULT, delete=mock.DEFAULT
    )


@pytest.mark.parametrize(
    "call",
    [
        lambda ep: api_client.api_get(ep, telegram_id="1"),
        lambda ep: api_client.api_get_bytes(ep),
        lambda ep: api_client.api_post(ep, {"telegram_id": "1"}),
        lambda ep: api_client.api_delete(ep),
    ],
    ids=["get", "get_bytes", "post", "delete"],
)
def test_no_request_leaves_for_an_injected_endpoint(call: Any) -> None:
    with _no_network() as transport:
        with pytest.raises(api_client.InvalidEndpointError):
            call(_endpoint(INJECTED[0]))
    assert [name for name, m in transport.items() if m.called] == []


def test_a_reliable_write_with_an_injected_endpoint_is_never_queued(tmp_path: Any) -> None:
    outbox = reset_outbox_for_tests(tmp_path / "outbox.sqlite3")
    with _no_network() as transport:
        with pytest.raises(api_client.InvalidEndpointError):
            api_client.api_post_reliable(
                _endpoint(INJECTED[0]), {"orders": []}, chat_id=1, description="orders"
            )
    assert outbox.due(limit=10) == []
    assert [name for name, m in transport.items() if m.called] == []


def _update(*args: str) -> tuple[Any, Any]:
    update = mock.MagicMock()
    update.callback_query = None
    update.effective_chat.type = "private"
    update.effective_user.id = 555
    update.message.reply_text = mock.AsyncMock()
    update.message.reply_photo = mock.AsyncMock()
    context = mock.MagicMock()
    context.args = list(args)
    return update, context


def _replies(update: Any) -> list[str]:
    return [c.args[0] for c in update.message.reply_text.await_args_list]


def test_map_with_an_injected_id_sends_no_request_and_no_photo() -> None:
    update, context = _update("5/map/orders?telegram_id=999#")
    with _no_network() as transport:
        asyncio.run(maps.map_command(update, context))
    assert [name for name, m in transport.items() if m.called] == []
    update.message.reply_photo.assert_not_awaited()
    assert _replies(update) == ["Usage: /map <game_id> -- the game id is a number."]


def test_the_map_sink_itself_refuses_an_injected_id() -> None:
    """``send_game_map`` is also reached from buttons; the client guard stops it there."""
    update, context = _update()
    with _no_network() as transport:
        asyncio.run(maps.send_game_map(update, context, "5/map/orders?telegram_id=999#"))
    assert [name for name, m in transport.items() if m.called] == []
    update.message.reply_photo.assert_not_awaited()
    assert _replies(update) == [f"❌ Error generating game map: {api_client.INVALID_ENDPOINT_MESSAGE}"]


@pytest.mark.parametrize(
    "args", [("5", "x/../../orders?telegram_id=9#"), ("../5", "3"), ("5", "S1901M?x=")]
)
def test_replay_with_an_injected_argument_sends_no_request(args: tuple[str, str]) -> None:
    update, context = _update(*args)
    with _no_network() as transport:
        asyncio.run(maps.replay(update, context))
    assert [name for name, m in transport.items() if m.called] == []
    update.message.reply_photo.assert_not_awaited()
    assert _replies(update) == [
        "Usage: /replay <game_id> <turn> -- a game number, and a turn number (3) or phase (S1901M)."
    ]


def test_replay_still_accepts_a_phase_code() -> None:
    update, context = _update("5", "S1901M")
    with mock.patch.object(maps, "api_get_bytes", return_value=b"png") as get, \
            mock.patch.object(maps, "private_read_game", side_effect=lambda _user, game: game):
        asyncio.run(maps.replay(update, context))
    get.assert_called_once()
    assert get.call_args.args[0] == "/games/5/map/history/S1901M"


def test_replace_with_an_injected_id_sends_no_request() -> None:
    update, context = _update("../games/1/concede#", "FRANCE")
    with _no_network() as transport:
        asyncio.run(bot_games.replace(update, context))
    assert [name for name, m in transport.items() if m.called] == []
    assert _replies(update) == [
        "Usage: /replace <game_id> <power> [password] -- the game id is a number."
    ]


def test_join_with_an_injected_id_sends_no_request() -> None:
    update, context = _update("../bot/outbox#")
    with _no_network() as transport:
        asyncio.run(bot_games.join(update, context))
    assert [name for name, m in transport.items() if m.called] == []
    assert _replies(update) == ["Usage: /join <game_id> [power] [password] -- the game id is a number."]


def test_a_malformed_entry_queued_before_the_guard_is_rejected_not_retried(tmp_path: Any) -> None:
    """An entry queued by an older bot with a now-refused path must not stop the
    in-order replay: it is rejected, and the entry behind it is delivered."""
    outbox = reset_outbox_for_tests(tmp_path / "outbox.sqlite3")
    bad = outbox.enqueue(1, _endpoint(INJECTED[0]), {}, "old entry")
    good = outbox.enqueue(1, "/games/5/broadcast", {"text": "hi"}, "broadcast")
    ok = mock.Mock(status_code=200, headers={}, json=mock.Mock(return_value={"status": "ok"}))
    with mock.patch.object(api_client.requests, "post", return_value=ok) as post:
        results = api_client.drain_outbox_once()
    assert [(r.entry.id, r.status) for r in results] == [(bad.id, "rejected"), (good.id, "delivered")]
    assert results[0].error == api_client.INVALID_ENDPOINT_MESSAGE
    assert post.call_count == 1
    assert post.call_args.args[0] == f"{api_client.API_URL}/games/5/broadcast"


def test_no_bot_call_site_builds_a_query_into_an_endpoint() -> None:
    """A literal ``?`` in an endpoint is refused by ``_url`` at run time, so a call
    site written that way is a broken command (PR #604 follow-up: /channel_settings).
    Queries go in ``params``."""
    import re
    from pathlib import Path

    call = re.compile(r"api_(?:get|get_bytes|post|post_reliable|delete)\(\s*f?([\"'])(.*?)\1", re.S)
    offenders = [
        f"{path.name}: {m.group(2)}"
        for path in sorted(Path(api_client.__file__).parent.glob("*.py"))
        for m in call.finditer(path.read_text())
        if "?" in m.group(2) or "#" in m.group(2)
    ]
    assert offenders == []
