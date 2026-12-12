"""The DAIDE game and its passcodes survive an API restart (EK3).

Each test plays a restart as production does one: a `DaideServer` built as
`_api_module`'s lifespan builds it (``resume=True``, a fixed ``passcode_key``)
is stopped, and a second one over the same database takes its place.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from engine.types import PhaseType, Season
from server._api_module import app  # noqa: F401 -- initialises the schema, as the API does
from server.api import shared as api_shared
from server.daide import tokens as t
from server.daide import wire
from server.daide.server import DaideServer
from server.daide.tokens import Token
from tests.test_daide_auto_process import TIMEOUT, Bot

pytestmark = [pytest.mark.integration, pytest.mark.database]

KEY = b"the host's secret"

Listeners = Callable[[], Awaitable[DaideServer]]


@pytest.fixture
async def listeners(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Listeners]:
    """Start a listener as the API's lifespan does; every one started is
    stopped at the end. The newest is `api.shared.daide_server`. The first one
    does not resume: the database is shared with other tests, so its `NME`
    must start a game of this test's own."""
    monkeypatch.setattr(api_shared, "main_loop", asyncio.get_running_loop())
    started: list[DaideServer] = []

    async def start() -> DaideServer:
        server = DaideServer(
            api_shared.game_service,
            db_service=api_shared.db_service,
            host="127.0.0.1",
            port=0,
            on_turn_ready=api_shared.maybe_auto_process,
            passcode_key=KEY,
            resume=bool(started),
        )
        monkeypatch.setattr(api_shared, "daide_server", server)
        await server.start()
        started.append(server)
        return server

    try:
        yield start
    finally:
        for server in started:
            await server.stop()


async def _iam(port: int, power: Token, passcode: int) -> tuple[Bot, list[Token]]:
    """A new connection: IM, then `IAM (power) (passcode)`; the reply."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    bot = Bot(reader, writer)
    bot.power = t.engine_power_name(power)
    await wire.write_message(writer, wire.InitialMessage())
    assert isinstance(await asyncio.wait_for(wire.read_message(reader), TIMEOUT), wire.RepresentationMessage)
    await bot.send(t.IAM, t.OPEN_PAREN, power, t.CLOSE_PAREN, t.OPEN_PAREN, Token.from_int(passcode), t.CLOSE_PAREN)
    return bot, await bot.recv()


async def _restart(listeners: Listeners, old: DaideServer, *bots: Bot) -> DaideServer:
    """Stop ``old`` (its clients get `OFF` and hang up) and start a new listener."""
    await old.stop()
    for bot in bots:
        bot.close()
    return await listeners()


async def test_a_restart_resumes_the_game_and_iam_with_the_old_passcode_reclaims_the_power(
    listeners: Listeners,
) -> None:
    first = await listeners()
    austria = await Bot.join(first.port, "bot-a")
    england = await Bot.join(first.port, "bot-e")
    game_id = first.game_id
    await austria.hold_all(game_id)  # stored on the game row: they survive too
    second = await _restart(listeners, first, austria, england)

    assert second.current_game_id == game_id
    austria_back, reply = await _iam(second.port, t.AUS, austria.passcode)
    assert reply[0] == t.YES
    england_back, reply = await _iam(second.port, t.ENG, england.passcode)
    assert reply[0] == t.YES
    try:
        await england_back.send(t.HLO)  # HLO repeats the passcode the client sent
        hlo = await england_back.recv()
        assert hlo[:7] == [
            t.HLO, t.OPEN_PAREN, t.ENG, t.CLOSE_PAREN, t.OPEN_PAREN, Token.from_int(england.passcode), t.CLOSE_PAREN,
        ]
        # The game goes on: ENGLAND's orders complete the turn.
        await england_back.hold_all(game_id)
        for bot in (austria_back, england_back):
            pushed = await bot.recv_until(t.NOW)
            assert pushed[-2][0] == t.SCO
        assert api_shared.game_service.meta(game_id)["phase_code"] == "F1901M"
        # A new NME after the restart takes a power nobody held, in the same game.
        france = await Bot.join(second.port, "bot-f")
        france.close()
        assert (second.game_id, france.power) == (game_id, "FRANCE")
    finally:
        austria_back.close()
        england_back.close()


async def test_a_wrong_passcode_is_still_refused_after_a_restart(listeners: Listeners) -> None:
    first = await listeners()
    austria = await Bot.join(first.port, "bot-a")
    # The row holds a keyed verifier, never the passcode itself.
    latest = api_shared.game_service._repo.latest_daide_game()
    assert latest is not None and latest[0] == first.game_id
    assert list(latest[2]) == ["AUSTRIA"]
    assert len(latest[2]["AUSTRIA"]) == 64 and latest[2]["AUSTRIA"] != str(austria.passcode)
    second = await _restart(listeners, first, austria)

    guesser, reply = await _iam(second.port, t.AUS, austria.passcode % 8191 + 1)
    guesser.close()
    assert reply[0] == t.REJ
    assert "AUSTRIA" not in second.sessions_for(second.game_id)


async def test_a_power_held_before_the_restart_still_holds_up_the_turn(listeners: Listeners) -> None:
    """A held power whose bot never comes back after the restart is waited on,
    as a dropped connection is (EK2): its passcode may yet reclaim it."""
    first = await listeners()
    austria = await Bot.join(first.port, "bot-a")
    england = await Bot.join(first.port, "bot-e")
    game_id = first.game_id
    second = await _restart(listeners, first, austria, england)

    assert second.unheld_powers(game_id) == frozenset({"FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"})
    austria_back, reply = await _iam(second.port, t.AUS, austria.passcode)
    assert reply[0] == t.YES
    try:
        await austria_back.hold_all(game_id)
        assert await austria_back.turn() == (Season.SPRING, PhaseType.MOVEMENT, 1901)
    finally:
        austria_back.close()


async def test_an_ended_daide_game_is_not_resumed(listeners: Listeners) -> None:
    first = await listeners()
    austria = await Bot.join(first.port, "bot-a")
    game_id = first.game_id
    absent = first.unheld_powers(game_id)
    await first.stop()
    austria.close()
    # The game ends while the API is down (its one held power votes a draw).
    result = api_shared.game_service.submit_draw_vote(game_id, "AUSTRIA", True, absent=absent)
    assert result["quorum_reached"] is True

    second = await listeners()
    assert second.current_game_id is None
    refused, reply = await _iam(second.port, t.AUS, austria.passcode)
    refused.close()
    assert reply[0] == t.REJ
    fresh = await Bot.join(second.port, "bot-a")
    fresh.close()
    assert second.game_id != game_id
    assert fresh.power == "AUSTRIA"


async def test_a_game_that_no_longer_loads_does_not_keep_the_listener_down(
    listeners: Listeners, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await listeners()
    austria = await Bot.join(first.port, "bot-a")
    game_id = first.game_id

    def broken(_game_id: str) -> None:
        raise KeyError("units")  # what `state_from_dict` raises on a damaged state_json

    monkeypatch.setattr(api_shared.game_service, "load", broken)
    second = await _restart(listeners, first, austria)
    monkeypatch.undo()

    # The socket is open and the listener holds no game; the next NME starts a new one.
    assert second.current_game_id is None
    fresh = await Bot.join(second.port, "bot-a")
    fresh.close()
    assert second.game_id != game_id
    assert fresh.power == "AUSTRIA"
