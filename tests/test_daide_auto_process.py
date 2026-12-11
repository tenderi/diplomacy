"""A DAIDE game advances without an admin and ends cleanly (EK2).

Real TCP clients against a real `DaideServer`, wired as `_api_module`'s lifespan
wires it (`on_turn_ready=api.shared.maybe_auto_process`, the listener installed
as `api.shared.daide_server`, the running loop as `api.shared.main_loop`):

- a `SUB` that completes the last held power's orders processes the turn, and
  the next phases follow the same way; powers no client holds do not block;
- `NOT (GOF)` holds the turn until that power's `GOF`;
- a solo sends `SLO`, `SMR` and `OFF`, closes the connections, and the next
  `NME` starts a new game.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest

from engine.serialization import state_to_dict
from engine.types import Hold, PhaseType, Season
from server._api_module import app  # noqa: F401 -- initialises the schema, as the API does
from server.api import shared as api_shared
from server.daide import clauses, wire
from server.daide import tokens as t
from server.daide.server import DaideServer
from server.daide.session import text_clause
from server.daide.tokens import Token
from server.game_service import kind_by_province_of

pytestmark = [pytest.mark.integration, pytest.mark.database]

TIMEOUT = 10


def _tokens(payload: bytes) -> list[Token]:
    return [Token.from_bytes(payload[i : i + 2]) for i in range(0, len(payload), 2)]


class Bot:
    """One DAIDE client over a real socket."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.power = ""
        self.passcode = 0

    @classmethod
    async def join(cls, port: int, name: str) -> "Bot":
        """IM, NME, YES (MAP): seated, with HLO, SCO and NOW read."""
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        bot = cls(reader, writer)
        await wire.write_message(writer, wire.InitialMessage())
        assert isinstance(await asyncio.wait_for(wire.read_message(reader), TIMEOUT), wire.RepresentationMessage)
        await bot.send(t.NME, *text_clause(name), *text_clause("1.0"))
        assert (await bot.recv())[0] == t.YES
        map_msg = await bot.recv()
        await bot.send(t.YES, t.OPEN_PAREN, *map_msg, t.CLOSE_PAREN)
        hlo = await bot.recv()
        assert hlo[0] == t.HLO
        bot.power = t.engine_power_name(hlo[2])
        bot.passcode = int(hlo[5])
        assert [(await bot.recv())[0], (await bot.recv())[0]] == [t.SCO, t.NOW]
        return bot

    async def send(self, *tokens_: Token) -> None:
        await wire.write_message(self.writer, wire.DiplomacyMessage(payload=b"".join(bytes(x) for x in tokens_)))

    async def recv(self) -> list[Token]:
        msg = await asyncio.wait_for(wire.read_message(self.reader), TIMEOUT)
        assert isinstance(msg, wire.DiplomacyMessage), msg
        return _tokens(msg.payload)

    async def recv_until(self, head: Token) -> list[list[Token]]:
        """Every message up to and including the first that starts with ``head``."""
        got: list[list[Token]] = []
        while not got or got[-1][0] != head:
            got.append(await self.recv())
        return got

    async def hold_all(self, game_id: str) -> None:
        """SUB a hold for each of this power's units; read the THXs."""
        state = api_shared.game_service.load(game_id).state
        units = sorted((u for u in state.units if u.power == self.power), key=lambda u: u.location.province)
        kinds = kind_by_province_of(state)
        orders = [
            clauses.encode_order(
                Hold(power=self.power, unit=u.location),
                phase_type=PhaseType.MOVEMENT,
                map=api_shared.game_service.map,
                kind_by_province=kinds,
            )
            for u in units
        ]
        await self.send(t.SUB, *[tok for order in orders for tok in order])
        for _ in orders:
            thx = await self.recv()
            assert thx[0] == t.THX and thx[-3:] == [t.OPEN_PAREN, t.MBV, t.CLOSE_PAREN], thx

    async def turn(self) -> tuple[Season, PhaseType, int]:
        """Ask NOW; the turn it names. Answered only after any processing the
        previous request started has finished (one request at a time)."""
        await self.send(t.NOW)
        now = await self.recv()
        assert now[0] == t.NOW
        return clauses.turn_from_clause(now[1:5])

    def close(self) -> None:
        self.writer.close()


@pytest.fixture
async def daide(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DaideServer]:
    server = DaideServer(
        api_shared.game_service,
        db_service=api_shared.db_service,
        host="127.0.0.1",
        port=0,
        on_turn_ready=api_shared.maybe_auto_process,
    )
    monkeypatch.setattr(api_shared, "daide_server", server)
    monkeypatch.setattr(api_shared, "main_loop", asyncio.get_running_loop())
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def test_the_last_held_power_s_orders_process_the_turn_and_the_game_goes_on(daide: DaideServer) -> None:
    austria = await Bot.join(daide.port, "bot-a")
    england = await Bot.join(daide.port, "bot-e")
    try:
        game_id = daide.game_id
        assert (austria.power, england.power) == ("AUSTRIA", "ENGLAND")
        assert api_shared.game_service.meta(game_id)["auto_process"] is True

        await austria.hold_all(game_id)
        # ENGLAND still owes orders: nothing happens. The five powers no client
        # holds are not waited on.
        assert await austria.turn() == (Season.SPRING, PhaseType.MOVEMENT, 1901)

        await england.hold_all(game_id)
        for bot in (austria, england):
            pushed = await bot.recv_until(t.NOW)
            heads = [m[0] for m in pushed]
            assert heads == [t.ORD] * (len(heads) - 2) + [t.SCO, t.NOW]
            assert clauses.turn_from_clause(pushed[-1][1:5]) == (Season.FALL, PhaseType.MOVEMENT, 1901)

        # Fall: holds everywhere change no centre, so no adjustment phase.
        await austria.hold_all(game_id)
        await england.hold_all(game_id)
        for bot in (austria, england):
            pushed = await bot.recv_until(t.NOW)
            assert clauses.turn_from_clause(pushed[-1][1:5]) == (Season.SPRING, PhaseType.MOVEMENT, 1902)
        assert api_shared.game_service.meta(game_id)["phase_code"] == "S1902M"
    finally:
        austria.close()
        england.close()


async def test_not_gof_holds_the_turn_until_gof(daide: DaideServer) -> None:
    austria = await Bot.join(daide.port, "bot-a")
    england = await Bot.join(daide.port, "bot-e")
    try:
        game_id = daide.game_id
        await austria.send(t.NOT, t.OPEN_PAREN, t.GOF, t.CLOSE_PAREN)
        assert await austria.recv() == [t.YES, t.OPEN_PAREN, t.NOT, t.OPEN_PAREN, t.GOF, t.CLOSE_PAREN, t.CLOSE_PAREN]
        assert api_shared.game_service.wait_flags(game_id) == frozenset({"AUSTRIA"})

        await austria.hold_all(game_id)
        await england.hold_all(game_id)
        # Every held power has complete orders, but AUSTRIA asked to wait.
        assert await england.turn() == (Season.SPRING, PhaseType.MOVEMENT, 1901)

        await austria.send(t.GOF)
        assert await austria.recv() == [t.YES, t.OPEN_PAREN, t.GOF, t.CLOSE_PAREN]
        for bot in (austria, england):
            pushed = await bot.recv_until(t.NOW)
            assert clauses.turn_from_clause(pushed[-1][1:5]) == (Season.FALL, PhaseType.MOVEMENT, 1901)
        assert api_shared.game_service.wait_flags(game_id) == frozenset()
    finally:
        austria.close()
        england.close()


async def test_a_dropped_client_still_holds_its_power_and_is_waited_on(daide: DaideServer) -> None:
    austria = await Bot.join(daide.port, "bot-a")
    england = await Bot.join(daide.port, "bot-e")
    game_id = daide.game_id
    england.close()
    try:
        for _ in range(50):  # let the server see the EOF
            if "ENGLAND" not in daide.sessions_for(game_id):
                break
            await asyncio.sleep(0.01)
        assert "ENGLAND" not in daide.sessions_for(game_id)
        assert "ENGLAND" not in daide.unheld_powers(game_id)  # its passcode reclaims it

        await austria.hold_all(game_id)
        assert await austria.turn() == (Season.SPRING, PhaseType.MOVEMENT, 1901)
    finally:
        austria.close()


def _solo_next_fall(game_id: str) -> None:
    """Put the game in Fall 1901 with AUSTRIA on 18 centres: its own, the 12
    neutral ones and ITALY's, whose units are gone (else they would take their
    centres back in Fall). Holding through Fall ends it in a solo, with ITALY
    out."""
    service = api_shared.game_service
    state = service.load(game_id).state
    ownership = dict(state.ownership)
    neutral = sorted(set(service.map.supply_centers) - set(ownership))
    for province in [*neutral, *(p for p, o in state.ownership.items() if o == "ITALY")]:
        ownership[province] = "AUSTRIA"
    assert sum(1 for o in ownership.values() if o == "AUSTRIA") == 18
    units = frozenset(u for u in state.units if u.power != "ITALY")
    fall = replace(state, season=Season.FALL, ownership=ownership, units=units)
    service.restore_snapshot(game_id, state_to_dict(fall), phase_code=fall.phase_name)


async def test_a_solo_sends_slo_smr_and_off_and_the_next_nme_starts_a_new_game(daide: DaideServer) -> None:
    austria = await Bot.join(daide.port, "bot-a")
    england = await Bot.join(daide.port, "bot-e")
    game_id = daide.game_id
    try:
        _solo_next_fall(game_id)
        await austria.hold_all(game_id)
        await england.hold_all(game_id)

        def summary(power: str, name: str, centres: int, eliminated: bool) -> list[Token]:
            group = [t.POWER_TOKEN_BY_ENGINE_NAME[power], *text_clause(name), *text_clause("1.0" if name else "")]
            group.append(Token.from_int(centres))
            if eliminated:
                group.append(Token.from_int(1901))
            return [t.OPEN_PAREN, *group, t.CLOSE_PAREN]

        await austria.recv_until(t.NOW)  # the turn has been processed by now
        await england.recv_until(t.NOW)
        end = api_shared.game_service.load(game_id).state
        assert end.status.value == "COMPLETED"
        expected_smr = [
            t.SMR,
            *clauses.turn_clause(end.season, end.phase_type, end.year),
            *summary("AUSTRIA", "bot-a", 18, False),
            *summary("ENGLAND", "bot-e", 3, False),
            *summary("FRANCE", "", 3, False),
            *summary("GERMANY", "", 3, False),
            *summary("ITALY", "", 0, True),
            *summary("RUSSIA", "", 4, False),
            *summary("TURKEY", "", 3, False),
        ]
        for bot in (austria, england):
            assert await bot.recv() == [t.OUT, t.OPEN_PAREN, t.ITA, t.CLOSE_PAREN]
            assert await bot.recv() == [t.SLO, t.OPEN_PAREN, t.AUS, t.CLOSE_PAREN]
            assert await bot.recv() == expected_smr
            assert await bot.recv() == [t.OFF]
            # ...and the server closes the connection.
            with pytest.raises((EOFError, ConnectionError)):
                await asyncio.wait_for(wire.read_message(bot.reader), TIMEOUT)

        assert daide.current_game_id is None
        fresh = await Bot.join(daide.port, "bot-new")
        try:
            assert daide.game_id != game_id
            assert fresh.power == "AUSTRIA"  # the old game's seats are gone
            assert api_shared.game_service.meta(daide.game_id)["phase_code"] == "S1901M"
        finally:
            fresh.close()
    finally:
        austria.close()
        england.close()


async def test_nme_after_the_game_ended_unseen_starts_a_new_game(daide: DaideServer) -> None:
    """A game that ended while no client was connected to hear it (an admin
    processed it, say) is not joined: the NME starts a new one."""
    first = await Bot.join(daide.port, "bot-a")
    game_id = daide.game_id
    first.close()
    state = api_shared.game_service.load(game_id).state
    from engine.types import GameStatus

    ended = replace(state, status=GameStatus.COMPLETED)
    api_shared.game_service.restore_snapshot(game_id, state_to_dict(ended), phase_code=ended.phase_name)

    second = await Bot.join(daide.port, "bot-b")
    try:
        assert daide.game_id != game_id
        assert second.power == "AUSTRIA"
    finally:
        second.close()


async def test_a_wait_flag_left_by_a_released_power_does_not_stall_the_game(daide: DaideServer) -> None:
    """A client may send NOT (GOF) between NME and HLO and then leave: its power
    is released, and so is its wait flag, or nobody could ever lower it."""
    austria = await Bot.join(daide.port, "bot-a")
    reader, writer = await asyncio.open_connection("127.0.0.1", daide.port)
    leaver = Bot(reader, writer)
    try:
        game_id = daide.game_id
        await wire.write_message(writer, wire.InitialMessage())
        await asyncio.wait_for(wire.read_message(reader), TIMEOUT)
        await leaver.send(t.NME, *text_clause("leaver"), *text_clause("1.0"))
        assert (await leaver.recv())[0] == t.YES
        assert (await leaver.recv())[0] == t.MAP
        await leaver.send(t.NOT, t.OPEN_PAREN, t.GOF, t.CLOSE_PAREN)
        assert (await leaver.recv())[0] == t.YES
        assert api_shared.game_service.wait_flags(game_id) == frozenset({"ENGLAND"})
        leaver.close()
        for _ in range(100):  # let the server see the EOF and release ENGLAND
            if "ENGLAND" in daide.unheld_powers(game_id):
                break
            await asyncio.sleep(0.01)
        assert "ENGLAND" in daide.unheld_powers(game_id)
        assert api_shared.game_service.wait_flags(game_id) == frozenset()

        await austria.hold_all(game_id)
        pushed = await austria.recv_until(t.NOW)
        assert clauses.turn_from_clause(pushed[-1][1:5]) == (Season.FALL, PhaseType.MOVEMENT, 1901)
    finally:
        austria.close()
        leaver.close()


async def test_a_stored_flag_of_an_unheld_power_does_not_refuse_the_locked_write(daide: DaideServer) -> None:
    """The readiness check and the locked write ignore the same powers: a flag
    an unheld power holds (one stored before EK2, say) must not make the write
    raise WaitFlagRaisedError after the check said ready, every time."""
    austria = await Bot.join(daide.port, "bot-a")
    try:
        game_id = daide.game_id
        api_shared.game_service.set_wait(game_id, "TURKEY", True)
        await austria.hold_all(game_id)
        pushed = await austria.recv_until(t.NOW)
        assert clauses.turn_from_clause(pushed[-1][1:5]) == (Season.FALL, PhaseType.MOVEMENT, 1901)
    finally:
        austria.close()


async def test_an_nme_racing_the_end_of_the_game_ends_it_for_the_seated_bots(daide: DaideServer) -> None:
    """The final turn is stored but its notification has not run when a new
    NME arrives: the seated bots still get SLO, SMR and OFF and are closed, and
    the NME gets a new game."""
    from engine.types import GameStatus

    austria = await Bot.join(daide.port, "bot-a")
    game_id = daide.game_id
    try:
        state = api_shared.game_service.load(game_id).state
        ended = replace(state, status=GameStatus.COMPLETED, winners=frozenset({"AUSTRIA"}))
        api_shared.game_service.restore_snapshot(game_id, state_to_dict(ended), phase_code=ended.phase_name)

        fresh = await Bot.join(daide.port, "bot-new")
        try:
            assert daide.game_id != game_id
            assert fresh.power == "AUSTRIA"
        finally:
            fresh.close()
        heads = [m[0] for m in await austria.recv_until(t.OFF)]
        assert heads == [t.SCO, t.NOW, t.SLO, t.SMR, t.OFF]
        with pytest.raises((EOFError, ConnectionError)):
            await asyncio.wait_for(wire.read_message(austria.reader), TIMEOUT)
    finally:
        austria.close()
