"""The waiting list is durable, atomic, and actually notifies people (G5).

The queue used to be `telegram_bot/games.py`'s `WAITING_LIST` module global, with
three defects these tests pin shut:

1. **Dropped on every restart** — the bot restarts on every deploy, so a
   partially filled queue vanished and the players in it were never told.
   Now a Postgres table, so `test_queue_survives_a_process_restart` is meaningful.
2. **The notification was a stub that only logged** —
   `logger.info(f"Would notify {telegram_id}: {message}")`. When the 7th player
   joined, the six already queued got *nothing*; only the 7th saw a reply,
   because that came from `wait()`'s own `reply_text`.
3. **Filling it was not atomic** — it created the game, joined seven players in a
   loop, then cleared the list. A failure inside the loop left an orphan game
   with a partial roster *and* an uncleared queue, so the next `/wait` tripped
   the threshold again and minted another orphan. It also took
   `waiting_list[:required_size]` but `clear()`ed everything, dropping an 8th
   queued player.
"""
from __future__ import annotations

import itertools
import time
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from tests.bot_client import BotTestClient

from server._api_module import app
from server.api import shared as api_shared
from server.api.routes.waiting_list import WAITING_LIST_SIZE
from tests.reliability_helpers import OutboxProbe

pytestmark = [pytest.mark.integration, pytest.mark.database]

_seq = itertools.count(1)


@pytest.fixture(autouse=True)
def _empty_queue():
    """The queue is global server state; isolate each test from the others."""
    api_shared.db_service.clear_waiting_list()
    yield
    api_shared.db_service.clear_waiting_list()


def _register(client: TestClient, tag: str) -> str:
    """Register a user with a linked numeric telegram_id; return the telegram_id."""
    stamp = f"{int(time.time() * 1000000)}_{tag}_{next(_seq)}"
    telegram_id = str(abs(hash(stamp)) % 10**9)
    resp = client.post(
        "/auth/register",
        json={"email": f"wl_{stamp}@example.com", "password": "testpass123"},
    )
    if resp.status_code != 200:
        pytest.skip("Database not available for waiting-list test")
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    user_id = int(client.get("/auth/me", headers=headers).json()["id"])
    api_shared.db_service.set_user_telegram_id(user_id, telegram_id)
    return telegram_id


def _join(client: TestClient, telegram_id: str) -> dict:
    resp = client.post(
        "/waiting_list/join",
        json={"telegram_id": telegram_id},
        headers={"X-Bot-Secret": api_shared.BOT_SECRET} if api_shared.BOT_SECRET else {},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _auth_join(client: TestClient, telegram_id: str) -> Any:
    """Join using the real auth path, returning the raw response for status checks."""
    return client.post(
        "/waiting_list/join",
        json={"telegram_id": telegram_id},
        headers={"X-Bot-Secret": api_shared.BOT_SECRET} if api_shared.BOT_SECRET else {},
    )


def _notified(probe: OutboxProbe) -> dict[str, list[str]]:
    """telegram_id -> every message queued for it in ``bot_outbox``.

    Notifications are outbox rows now, not ``requests.post`` calls, so the
    old two-module patching subtlety is gone with the patch.
    """
    return probe.by_recipient()


def _assigned_power(messages: list[str]) -> str:
    """The power named in a player's "you've been assigned X" DM."""
    for message in messages:
        if "assigned" in message:
            return message.split("assigned ")[1].split(".")[0].strip("*")
    raise AssertionError(f"no assignment message among {messages}")


def test_partial_queue_creates_no_game() -> None:
    client = BotTestClient(app)
    for i in range(WAITING_LIST_SIZE - 1):
        result = _join(client, _register(client, f"p{i}"))
        assert result["game_created"] is False
        assert result["size"] == i + 1
    assert client.get("/waiting_list").json() == {
        "size": WAITING_LIST_SIZE - 1,
        "required": WAITING_LIST_SIZE,
        "slots_remaining": 1,
    }


def test_filling_the_queue_notifies_everyone_in_it() -> None:
    """The headline G5 fix: all seven players are told, not just the last one.

    The old `notify_callback` only wrote a log line, so the six already-queued
    players learned nothing — the 7th's reply came from `wait()` itself.
    """
    client = BotTestClient(app)
    ids = [_register(client, f"p{i}") for i in range(WAITING_LIST_SIZE)]

    for telegram_id in ids[:-1]:
        assert _join(client, telegram_id)["game_created"] is False

    with OutboxProbe() as mock_post:
        result = _join(client, ids[-1])

    assert result["game_created"] is True
    assert result["game_id"]

    notified = _notified(mock_post)
    assert set(notified) == set(ids), (
        f"not every queued player was notified: missing {set(ids) - set(notified)}"
    )
    # Each is told their own power, and the seven powers are all distinct.
    powers = [_assigned_power(messages) for messages in notified.values()]
    assert len(set(powers)) == WAITING_LIST_SIZE, powers
    assert result["assignments"] and set(result["assignments"]) == set(powers)
    # One DM per player, not a "created" and then a "now full" back to back.
    game_id = result["game_id"]
    for telegram_id, messages in notified.items():
        power = next(p for p, t in result["assignments"].items() if t == telegram_id)
        assert messages == [
            f"🎮 Game {game_id} is full and ready! You've been assigned {power}. Good luck to all players."
        ]


def test_queue_is_emptied_by_a_successful_fill() -> None:
    client = BotTestClient(app)
    ids = [_register(client, f"p{i}") for i in range(WAITING_LIST_SIZE)]
    with OutboxProbe():
        for telegram_id in ids:
            _join(client, telegram_id)
    assert client.get("/waiting_list").json()["size"] == 0


def test_an_eighth_player_is_held_for_the_next_game_not_dropped() -> None:
    """The old code took `[:7]` but `clear()`ed everything, losing the 8th.

    Driven through `try_fill_waiting_list` with eight entries seeded via the DAL
    rather than eight `/waiting_list/join` calls: joining fills the queue the
    moment it reaches seven, so there is no way to have eight queued *and* an
    unfilled queue over HTTP. Seeding directly is the only way to exercise the
    "more than enough waiting" branch at all.
    """
    from server.api.routes.waiting_list import try_fill_waiting_list

    client = BotTestClient(app)
    ids = [_register(client, f"p{i}") for i in range(WAITING_LIST_SIZE + 1)]
    for telegram_id in ids:
        assert api_shared.db_service.add_to_waiting_list(telegram_id)
    assert api_shared.db_service.count_waiting_list() == WAITING_LIST_SIZE + 1

    with OutboxProbe() as mock_post:
        created = try_fill_waiting_list()

    assert created is not None
    # Exactly seven consumed; the eighth is held for the next game.
    assert api_shared.db_service.count_waiting_list() == 1

    remaining = api_shared.db_service.get_waiting_list()
    assert len(remaining) == 1
    assert remaining[0] == ids[-1], (
        f"FIFO violated: expected the newest joiner to remain, got {remaining}"
    )

    notified = _notified(mock_post)
    assert set(notified) == set(ids[:-1]), (
        "the wrong seven were placed, or the eighth was pulled in early"
    )
    assert ids[-1] not in notified


def test_a_failure_mid_fill_leaves_the_queue_intact_and_mints_no_orphan() -> None:
    """G5's "done when": make the join call raise and check nothing is lost.

    The old code created the game first, so a failure in the join loop left an
    orphan game *and* an uncleared queue — and the next `/wait` tripped the
    threshold again and minted another orphan. Claiming the entries first, then
    validating, means a failure re-queues exactly what it took.
    """
    client = BotTestClient(app)
    ids = [_register(client, f"p{i}") for i in range(WAITING_LIST_SIZE)]
    for telegram_id in ids[:-1]:
        _join(client, telegram_id)

    games_before = len(client.get("/games").json()["games"])

    # Fail on the 4th power assignment, mid-loop.
    real_create_player = api_shared.db_service.create_player
    calls = {"n": 0}

    def flaky_create_player(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 4:
            raise RuntimeError("simulated database failure on the 4th player")
        return real_create_player(*args, **kwargs)

    with patch.object(api_shared.db_service, "create_player", side_effect=flaky_create_player), \
         OutboxProbe():
        result = _join(client, ids[-1])

    assert result["game_created"] is False, "reported success despite a mid-fill failure"

    # Every player is still queued -- nobody silently lost their place.
    queued = set(api_shared.db_service.get_waiting_list())
    assert queued == set(ids), f"queue was corrupted by the failure: {queued}"

    # And the retry works, rather than compounding the problem.
    with OutboxProbe() as mock_post:
        retry = _join(client, ids[-1])
    assert retry["game_created"] is True, "the queue could not recover"
    assert set(_notified(mock_post)) == set(ids)

    # Exactly one game: the retry's. The failed attempt's half-seated game is
    # deleted on the spot (W11 added the single-game delete; before it, the orphan
    # was a documented residual left in the games list).
    games_after = len(client.get("/games").json()["games"])
    assert games_after - games_before == 1, (
        f"created {games_after - games_before} games; the failed attempt left an orphan"
    )


def test_joining_twice_does_not_take_two_slots() -> None:
    client = BotTestClient(app)
    telegram_id = _register(client, "dup")
    first = _join(client, telegram_id)
    second = _join(client, telegram_id)
    assert first["status"] == "queued"
    assert second["status"] == "already_queued"
    assert second["size"] == 1


def test_leaving_the_queue() -> None:
    client = BotTestClient(app)
    telegram_id = _register(client, "leaver")
    _join(client, telegram_id)
    resp = client.post(
        "/waiting_list/leave",
        json={"telegram_id": telegram_id},
        headers={"X-Bot-Secret": api_shared.BOT_SECRET} if api_shared.BOT_SECRET else {},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "removed"
    assert resp.json()["size"] == 0

    # Leaving twice is not an error, just a no-op.
    again = client.post(
        "/waiting_list/leave",
        json={"telegram_id": telegram_id},
        headers={"X-Bot-Secret": api_shared.BOT_SECRET} if api_shared.BOT_SECRET else {},
    )
    assert again.json()["status"] == "not_queued"


def test_unregistered_telegram_id_is_refused() -> None:
    """Queueing someone with no account would fail later, at game creation."""
    client = BotTestClient(app)
    resp = _auth_join(client, "999999999999")
    assert resp.status_code == 404, resp.text
    assert "register" in resp.json()["detail"].lower()


def test_queue_survives_a_process_restart() -> None:
    """The whole point of persisting it: a deploy must not drop the queue.

    A fresh `TestClient` and a fresh `DatabaseService` stand in for a restarted
    bot/API process. With the old module global this assertion was impossible to
    write, because the queue lived in the process that just died.
    """
    from persistence.database_service import DatabaseService
    from server.db_config import SQLALCHEMY_DATABASE_URL

    client = BotTestClient(app)
    ids = [_register(client, f"p{i}") for i in range(3)]
    for telegram_id in ids:
        _join(client, telegram_id)

    fresh = DatabaseService(SQLALCHEMY_DATABASE_URL)
    assert fresh.count_waiting_list() == 3
    assert set(fresh.get_waiting_list()) == set(ids)


def test_claim_is_all_or_nothing() -> None:
    """`claim_waiting_list_entries` must never hand back a partial roster.

    A partial claim is how you get a game with four players and three ghosts.
    """
    db = api_shared.db_service
    db.clear_waiting_list()
    for i in range(3):
        db.add_to_waiting_list(f"claim_{i}")

    assert db.claim_waiting_list_entries(WAITING_LIST_SIZE) == []
    assert db.count_waiting_list() == 3, "a failed claim consumed entries"

    claimed = db.claim_waiting_list_entries(3)
    assert claimed == ["claim_0", "claim_1", "claim_2"], claimed
    assert db.count_waiting_list() == 0


def test_requeue_preserves_order_at_the_front() -> None:
    """Players who nearly got a game keep their place ahead of newcomers."""
    db = api_shared.db_service
    db.clear_waiting_list()
    claimed = ["early_a", "early_b"]
    db.add_to_waiting_list("latecomer")
    db.requeue_waiting_list_entries(claimed)

    order = db.get_waiting_list()
    assert order == ["early_a", "early_b", "latecomer"], order


def test_requeue_is_idempotent() -> None:
    """A double re-queue must not violate the UNIQUE constraint or duplicate a slot."""
    db = api_shared.db_service
    db.clear_waiting_list()
    entries = ["dup_a"]
    db.requeue_waiting_list_entries(entries)
    db.requeue_waiting_list_entries(entries)
    assert db.count_waiting_list() == 1


@pytest.mark.integration
def test_a_browser_account_cannot_queue_or_dequeue_a_telegram_id() -> None:
    """Track S: a Bearer token is free via /auth/register, so ``require_bot_or_user``
    let any browser account enqueue -- or kick out -- an arbitrary telegram_id.
    The queue is the bot's; only the bot secret may write it."""
    client = BotTestClient(app)
    telegram_id = _register(client, "victim")
    assert _join(client, telegram_id)["status"] == "queued"
    stranger = client.post(
        "/auth/register",
        json={"email": f"wl_stranger_{int(time.time() * 1000000)}@example.com", "password": "testpass123"},
    )
    headers = {"Authorization": f"Bearer {stranger.json()['access_token']}"}

    resp = client.post("/waiting_list/leave", json={"telegram_id": telegram_id}, headers=headers)
    assert resp.status_code == 401, resp.text
    assert client.get("/waiting_list").json()["size"] >= 1

    resp = client.post("/waiting_list/join", json={"telegram_id": telegram_id}, headers=headers)
    assert resp.status_code == 401, resp.text


def test_every_seated_player_sees_the_new_game_straight_away() -> None:
    """The fill notification carries a game-menu button; the bot resolves it from the
    player's (cached) game list, which must not still say "no games"."""
    client = BotTestClient(app)
    ids = [_register(client, f"c{i}") for i in range(WAITING_LIST_SIZE)]
    bot = {"X-Bot-Secret": "test_bot_secret_for_tests"}
    for telegram_id in ids:
        assert client.get(f"/users/{telegram_id}/games", headers=bot).json()["games"] == []  # warm the cache
    for telegram_id in ids[:-1]:
        _join(client, telegram_id)
    game_id = str(_join(client, ids[-1])["game_id"])
    for telegram_id in ids:
        assert [str(g["game_id"]) for g in client.get(f"/users/{telegram_id}/games", headers=bot).json()["games"]] == [game_id]


def test_a_queue_game_runs_itself_once_all_seven_have_ordered() -> None:
    """Nobody created a queue game and it has no deadline, so it must process itself:
    auto_process is on, and the seventh set of orders ends Spring 1901."""
    client = BotTestClient(app)
    ids = [_register(client, f"a{i}") for i in range(WAITING_LIST_SIZE)]
    for telegram_id in ids[:-1]:
        _join(client, telegram_id)
    result = _join(client, ids[-1])
    game_id = str(result["game_id"])
    bot = {"X-Bot-Secret": "test_bot_secret_for_tests"}

    assert client.get(f"/games/{game_id}/orders_status").json()["auto_process"] is True
    units = client.get(f"/games/{game_id}/state").json()["units_by_power"]
    by_power = {
        power: [f"{u['kind']} {u['location']} H" for u in units[power]]
        for power in result["assignments"]
    }
    owner = result["assignments"]
    last = None
    for power, orders in by_power.items():
        resp = client.post(
            "/games/set_orders",
            json={"telegram_id": owner[power], "game_id": game_id, "power": power, "orders": orders},
            headers=bot,
        )
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if power != list(by_power)[-1]:
            assert last["auto_processed"] == 0
    assert last is not None and last["auto_processed"] == 1
    assert client.get(f"/games/{game_id}/state").json()["phase"] == "F1901M"


def test_a_quit_and_join_at_turn_0_does_not_announce_the_start_again() -> None:
    """DO3: the fill's "created"/"now full" DMs are the start announcement, so a
    player who quits before the first turn and is replaced does not make the
    whole table hear "has started!" a second time (architecture §DF3)."""
    from tests.test_quit_and_replace import _as, _telegram_user

    client = BotTestClient(app)
    ids = [_register(client, f"r{i}") for i in range(WAITING_LIST_SIZE)]
    for telegram_id in ids[:-1]:
        _join(client, telegram_id)
    result = _join(client, ids[-1])
    game_id = str(result["game_id"])
    power, quitter = next(iter(result["assignments"].items()))
    assert client.post(f"/games/{game_id}/quit", json=_as(quitter)).status_code == 200
    newcomer = _telegram_user(client, "wl newcomer")
    with OutboxProbe() as probe:
        joined = client.post(f"/games/{game_id}/join", json=_as(newcomer, power=power))
    assert joined.status_code == 200, joined.text
    assert [m for m in probe.messages() if "has started!" in m] == []
