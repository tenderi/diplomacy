"""A `DRW` completes in a DAIDE game with fewer than seven bots (EK4).

The powers no DAIDE client holds play by civil disorder and can never vote, so
they are left out of the draw quorum, as they are left out of the turn (EK2).
Real TCP clients against a real `DaideServer`, wired as in
`tests/test_daide_auto_process.py`.
"""

from __future__ import annotations

import asyncio

import pytest

from fastapi.testclient import TestClient

from server._api_module import app
from server.api import shared as api_shared
from server.daide import wire
from server.daide import tokens as t
from server.daide.server import DaideServer
from server.daide.session import text_clause
from tests.test_daide_auto_process import TIMEOUT, Bot, daide  # noqa: F401 -- `daide` is a fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

ALL_POWERS = ["AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"]


async def _drw(bot: Bot) -> None:
    await bot.send(t.DRW)
    assert await bot.recv() == [t.YES, t.OPEN_PAREN, t.DRW, t.CLOSE_PAREN]


async def _assert_draw_ended(bot: Bot) -> None:
    assert await bot.recv() == [t.DRW]
    assert (await bot.recv())[0] == t.SMR
    assert await bot.recv() == [t.OFF]


async def test_two_bots_holding_two_powers_reach_a_draw(daide: DaideServer) -> None:
    austria = await Bot.join(daide.port, "bot-a")
    england = await Bot.join(daide.port, "bot-e")
    game_id = daide.game_id
    try:
        await _drw(austria)
        # One of the two held powers has voted: the five unheld ones are not owed.
        votes = TestClient(app).get(f"/games/{game_id}/draw_vote_status").json()
        assert (votes["required"], votes["votes"], votes["quorum_reached"]) == (
            ["AUSTRIA", "ENGLAND"],
            ["AUSTRIA"],
            False,
        )
        assert api_shared.game_service.meta(game_id)["status"] == "active"

        await _drw(england)
        for bot in (austria, england):
            await _assert_draw_ended(bot)
        end = api_shared.game_service.load(game_id).state
        assert end.status.value == "COMPLETED"
        # A draw is shared by every surviving power, held or not.
        assert sorted(end.winners) == ALL_POWERS
        assert daide.current_game_id is None
    finally:
        austria.close()
        england.close()


async def test_a_dropped_client_still_holds_its_power_and_owes_its_vote(daide: DaideServer) -> None:
    """A seated client whose connection dropped keeps its power (it may
    reclaim it with `IAM`), so its vote is still needed."""
    austria = await Bot.join(daide.port, "bot-a")
    england = await Bot.join(daide.port, "bot-e")
    game_id = daide.game_id
    england.close()
    try:
        for _ in range(50):
            if "ENGLAND" not in daide.sessions_for(game_id):
                break
            await asyncio.sleep(0.01)
        await _drw(austria)
        assert await austria.turn()  # answered: no DRW was pushed before it
        assert api_shared.game_service.meta(game_id)["status"] == "active"
    finally:
        austria.close()


async def test_a_released_power_leaves_the_quorum_and_the_votes_cast_end_the_game(daide: DaideServer) -> None:
    """A client takes ENGLAND with NME and leaves before HLO: ENGLAND is
    released, as its wait flag is (EK2). AUSTRIA's vote is then the whole
    quorum, and the game ends at once."""
    austria = await Bot.join(daide.port, "bot-a")
    reader, writer = await asyncio.open_connection("127.0.0.1", daide.port)
    leaver = Bot(reader, writer)
    game_id = daide.game_id
    try:
        await wire.write_message(writer, wire.InitialMessage())
        await asyncio.wait_for(wire.read_message(reader), TIMEOUT)
        await leaver.send(t.NME, *text_clause("leaver"), *text_clause("1.0"))
        assert (await leaver.recv())[0] == t.YES
        assert (await leaver.recv())[0] == t.MAP
        await _drw(austria)
        assert api_shared.game_service.meta(game_id)["status"] == "active"  # ENGLAND's vote is owed

        leaver.close()
        await _assert_draw_ended(austria)
        assert api_shared.game_service.load(game_id).state.status.value == "COMPLETED"
    finally:
        austria.close()
        leaver.close()


async def test_a_game_with_telegram_seats_keeps_its_full_quorum(daide: DaideServer) -> None:
    """Only the listener's own game leaves unheld powers out. Another game --
    even one a listener was built on -- needs every surviving power's vote."""
    bot = await Bot.join(daide.port, "bot-a")  # the listener's game exists
    try:
        other = api_shared.game_service.create_game()
        assert api_shared.daide_unheld_powers(other) == frozenset()
        api_shared.game_service.submit_draw_vote(other, "AUSTRIA", True, absent=api_shared.daide_unheld_powers(other))
        votes = api_shared.game_service.get_draw_votes(other, absent=api_shared.daide_unheld_powers(other))
        assert (votes["required"], votes["missing"]) == (ALL_POWERS, ALL_POWERS[1:])

        # A listener built on an existing (non-DAIDE) game holds no passcodes,
        # so every power is unheld; none is absent all the same.
        on_existing = DaideServer(api_shared.game_service, game_id=other)
        assert on_existing.unheld_powers(other) == frozenset(ALL_POWERS)
        assert on_existing.absent_powers(other) == frozenset()
    finally:
        bot.close()
