"""Concurrency and write guards that no other test reaches (BH3).

Each test drives one guard through the route a client calls and pins the exact
status and message: the per-game process-turn lock, a game that finished while a
draw vote or a concession was in flight, adjudication retries running out, and
joining a finished game. ``tests/test_idempotency_middleware.py`` covers the
idempotency guards.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from tests.bot_client import BotTestClient

from engine.serialization import state_to_dict
from persistence.game_repo import PhaseInputsChangedError
from server._api_module import app
from server.api.shared import game_service, phase_label
from server.game_service import _ADJUDICATION_ATTEMPTS
from tests.conftest import _get_db_url
from tests.test_concurrent_processing import BOT, _game_with_an_order
from tests.test_quit_and_replace import BOT_SECRET, _as, _telegram_user

pytestmark = [pytest.mark.unit, pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")]

ALL_DRAWN = "drawn between AUSTRIA, ENGLAND, FRANCE, GERMANY, ITALY, RUSSIA, TURKEY"


@pytest.fixture
def client() -> TestClient:
    return BotTestClient(app)


def _end_in_a_draw(game_id: str) -> None:
    """Another request finishes the game: a draw among every power on the board."""
    drawn = game_service.load(game_id).draw()
    game_service._repo.save_state(
        game_id, state_to_dict(drawn.state), phase_code=drawn.state.phase_name, status="completed"
    )


def _load_active_first(game_id: str) -> Callable[[str], Any]:
    """``GameService.load`` that hands the request the board from before the game
    ended (as if the draw landed just after its read), then the real one."""
    stale = game_service.load(game_id)
    real_load = game_service.load
    calls = {"n": 0}

    def load(gid: str) -> Any:
        calls["n"] += 1
        return stale if calls["n"] == 1 else real_load(gid)

    return load


class _HeldLock(asyncio.Lock):
    """Held by another request in this worker; waiting on it fails the test
    instead of hanging it."""

    async def acquire(self) -> bool:
        raise AssertionError("the route waited on a lock another request holds")


def test_process_turn_while_the_lock_is_held_is_409(client: TestClient) -> None:
    game_id, _ = _game_with_an_order(client)
    held = _HeldLock()
    asyncio.run(asyncio.Lock.acquire(held))
    assert held.locked()
    with patch("server.api.routes.games.get_process_turn_lock", return_value=held) as get_lock:
        resp = client.post(f"/games/{game_id}/process_turn", headers=BOT)
    get_lock.assert_called_once_with(game_id)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Turn processing already in progress for this game"
    assert game_service.meta(game_id)["phase_code"] == "S1901M"
    assert game_service._repo.get_pending_orders(game_id) == {"FRANCE": ["A PAR - BUR"]}


def test_a_draw_vote_on_a_game_that_ended_meanwhile_is_the_game_over_error(client: TestClient) -> None:
    game_id, tg = _game_with_an_order(client)
    load = _load_active_first(game_id)
    _end_in_a_draw(game_id)
    with patch.object(game_service, "load", side_effect=load):
        resp = client.post(f"/games/{game_id}/draw_vote", json=_as(tg, power="FRANCE", vote=True))
    assert resp.status_code == 409
    assert resp.json()["detail"] == f"Game {game_id} is {ALL_DRAWN}; draw votes are no longer accepted"
    assert game_service._repo.get_draw_votes(game_id) == {}


def test_a_deciding_vote_that_loses_to_a_draw_already_made_is_the_game_over_error(client: TestClient) -> None:
    """FRANCE's yes is recorded and reaches quorum, but before its draw is
    written a concurrent deciding vote has ended the game."""
    game_id, tg = _game_with_an_order(client)
    repo = game_service._repo
    real_modify = repo.modify_draw_votes

    def vote_then_someone_draws(*args: Any, **kwargs: Any) -> Any:
        votes = real_modify(*args, **kwargs)
        _end_in_a_draw(game_id)
        return votes

    with patch.object(repo, "modify_draw_votes", side_effect=vote_then_someone_draws):
        resp = client.post(f"/games/{game_id}/draw_vote", json=_as(tg, power="FRANCE", vote=True))
    assert resp.status_code == 409
    assert resp.json()["detail"] == f"Game {game_id} is {ALL_DRAWN}; draw votes are no longer accepted"
    assert game_service.load(game_id).state.winners == frozenset(
        {"AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"}
    )


def test_a_concession_on_a_game_that_ended_meanwhile_is_refused_and_leaves_the_draw(client: TestClient) -> None:
    """A draw does not move the phase, so the phase guard alone let a concession
    computed before the draw write its still-active board over the finished game."""
    game_id, tg = _game_with_an_order(client)
    load = _load_active_first(game_id)
    _end_in_a_draw(game_id)
    with patch.object(game_service, "load", side_effect=load):
        resp = client.post(f"/games/{game_id}/concede", json=_as(tg, power="FRANCE"))
    assert resp.status_code == 409
    assert resp.json()["detail"] == f"Game {game_id} is {ALL_DRAWN}; a power can no longer concede"
    after = game_service.load(game_id).state
    assert after.status.value == "COMPLETED"
    assert game_service.meta(game_id)["status"] == "completed"
    assert any(u.power == "FRANCE" for u in after.units)


def test_adjudication_retries_running_out_is_409_and_changes_nothing(client: TestClient) -> None:
    game_id, _ = _game_with_an_order(client)
    repo = game_service._repo
    changed = PhaseInputsChangedError(
        f"game {game_id}: orders or the board changed while the turn was being adjudicated"
    )
    with patch.object(repo, "save_state", side_effect=changed) as save:
        resp = client.post(f"/games/{game_id}/process_turn", headers=BOT)
    assert save.call_count == _ADJUDICATION_ATTEMPTS == 5
    assert resp.status_code == 409
    assert resp.json()["detail"] == (
        f"game {game_id}: orders or the board changed while the turn was being adjudicated"
    )
    assert game_service.meta(game_id)["phase_code"] == "S1901M"
    assert repo.get_pending_orders(game_id) == {"FRANCE": ["A PAR - BUR"]}


def test_joining_a_finished_game_is_409(client: TestClient) -> None:
    game_id, _ = _game_with_an_order(client)
    _end_in_a_draw(game_id)
    late = _telegram_user(client, "latecomer")
    resp = client.post(f"/games/{game_id}/join", json=_as(late, power="ENGLAND"))
    assert resp.status_code == 409
    assert resp.json()["detail"] == f"Game {game_id} has ended; it cannot be joined."


def test_a_group_game_needs_the_real_bot_secret_not_any_body_secret(client: TestClient) -> None:
    """The header case is in ``test_group_games_api``; a bearer user who also
    puts a wrong ``bot_secret`` in the body is still not the bot."""
    email = f"chan_{time.time_ns()}@example.com"
    token = client.post("/auth/register", json={"email": email, "password": "testpass123"}).json()["access_token"]
    group = str(-(10**12) - time.time_ns() % 10**9)
    resp = client.post(
        "/games/create",
        json={"map_name": "standard", "channel_id": group, "bot_secret": BOT_SECRET + "x"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Only the bot creates a game for a Telegram group."
    assert client.get(f"/channels/{group}/game", headers=BOT).json() == {"linked": False}


def test_two_powers_conceding_together_both_leave_the_board(client: TestClient) -> None:
    """FRANCE and ITALY concede in the same phase and both requests load the
    board before either writes. ``concede`` used to write the board it loaded, so
    ITALY's write put FRANCE's units and centres back; the removal is now applied
    to the board on the locked row."""
    game_id, _ = _game_with_an_order(client)
    # Open seats (not dummies) keep the game going once FRANCE, its only
    # player, has left (BZ4), and GERMANY's missing vote keeps it from a draw.
    for power in ("GERMANY", "TURKEY"):
        game_service.set_dummy(game_id, power, False)
    repo = game_service._repo
    repo.modify_pending_orders(game_id, lambda pending: {**pending, "ITALY": ["A VEN H"], "GERMANY": ["A MUN H"]})
    repo.modify_draw_votes(game_id, lambda votes: {"FRANCE": "yes", "ITALY": "yes", "TURKEY": "yes"})
    loaded = game_service.load(game_id)
    with patch.object(game_service, "load", return_value=loaded):
        france = game_service.concede(game_id, "FRANCE")
        italy = game_service.concede(game_id, "ITALY")
    assert france == {"status": "ok", "power": "FRANCE", "game_status": "ACTIVE", "eliminated": True, "winners": [], "ended_game": False, "how": None}
    assert italy == {"status": "ok", "power": "ITALY", "game_status": "ACTIVE", "eliminated": True, "winners": [], "ended_game": False, "how": None}

    after = game_service.load(game_id).state
    gone = ("FRANCE", "ITALY")
    assert after.units == frozenset(u for u in loaded.state.units if u.power not in gone)
    assert len(after.units) == 22 - 3 - 3
    assert after.ownership == {p: o for p, o in loaded.state.ownership.items() if o not in gone}
    assert len(after.ownership) == 22 - 3 - 3
    assert after.phase_name == "S1901M"
    assert after.status.value == "ACTIVE"
    assert game_service.meta(game_id)["phase_code"] == "S1901M"
    assert repo.get_pending_orders(game_id) == {"GERMANY": ["A MUN H"]}
    assert repo.get_draw_votes(game_id) == {"TURKEY": "yes"}


def test_changing_a_dummy_on_a_game_that_ended_meanwhile_is_the_game_over_error(client: TestClient) -> None:
    """The creator opens GERMANY again, read on the still-active board, while a
    draw ends the game: the locked ``modify_dummy_powers`` refuses the finished
    game and the route says how it ended instead of a bare 409."""
    game_id, tg = _game_with_an_order(client)
    before = sorted(game_service.dummy_powers(game_id))
    assert "GERMANY" in before
    load = _load_active_first(game_id)
    _end_in_a_draw(game_id)
    with patch.object(game_service, "load", side_effect=load):
        resp = client.post(f"/games/{game_id}/dummies", json=_as(tg, power="GERMANY", dummy=False))
    assert resp.status_code == 409
    assert resp.json()["detail"] == f"Game {game_id} is {ALL_DRAWN}; civil-disorder powers can no longer be changed"
    assert sorted(game_service.dummy_powers(game_id)) == before


def test_switching_auto_process_on_a_finished_game_is_409(client: TestClient) -> None:
    game_id, tg = _game_with_an_order(client)
    auto_before = game_service.meta(game_id)["auto_process"]
    _end_in_a_draw(game_id)
    resp = client.post(f"/games/{game_id}/auto_process", json=_as(tg, enabled=not auto_before))
    assert resp.status_code == 409
    assert resp.json()["detail"] == f"Game {game_id} is {ALL_DRAWN}; auto-processing can no longer be changed"
    assert game_service.meta(game_id)["auto_process"] == auto_before


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned-to-S1901M"])
def test_clearing_orders_while_the_turn_is_processed_clears_nothing_of_the_new_phase(
    client: TestClient, pinned: bool
) -> None:
    """The clear read S1901M, then the turn was processed and FRANCE ordered for
    F1901M before the clear wrote: the clear is refused for its own phase and the
    new phase's orders survive. A clear pinned to its phase (the bot's queued
    clear) is told the phase moved on, with the machine-readable code."""
    game_id, tg = _game_with_an_order(client)

    def turn_processed_meanwhile(*_args: Any) -> None:
        game_service.process_turn(game_id)
        game_service.submit_orders(game_id, "FRANCE", ["A BUR - MAR"])

    body = _as(tg, expected_phase_code="S1901M") if pinned else _as(tg)
    with patch("server.api.routes.orders._refuse_if_stale", side_effect=turn_processed_meanwhile):
        resp = client.post(f"/games/{game_id}/orders/FRANCE/clear", json=body)
    assert resp.status_code == 409
    if pinned:
        assert resp.headers["X-Error-Code"] == "phase_moved"
        assert resp.json()["detail"] == (
            f"The game has moved on to {phase_label('F1901M')}; nothing was cleared. Check the new board."
        )
    else:
        assert resp.json()["detail"] == (
            "The turn was processed while your orders were being cleared; none were cleared. "
            "Check the new board and try again."
        )
    assert game_service.meta(game_id)["phase_code"] == "F1901M"
    assert game_service._repo.get_pending_orders(game_id) == {"FRANCE": ["A BUR - MAR"]}
