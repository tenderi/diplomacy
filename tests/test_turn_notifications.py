"""Both `process_turn` triggers must notify the same people (G3).

Before this, the two paths told players wildly different amounts:

- **deadline-triggered** (`api/shared.py:process_due_deadlines`) DM'd every player,
  reset the reminder flag, and posted a notification plus a freshly rendered map
  to any linked channel;
- **manually triggered** (`POST /games/{id}/process_turn`) notified **only** when
  the game had just ended. The ordinary case — everyone submitted, one player
  pressed the button — sent nothing to the other six players and posted nothing
  to the channel.

So the failure case was richly instrumented and the success case was silent. Both
now go through `shared.notify_turn_processed`; these tests pin that they agree, by
driving both triggers against the *same* fake notifier and comparing recipients.

The interesting assertion is not "a notification was sent" but "the same set of
players is reached either way, minus the caller" — a bolt-on `notify_players` call
on the manual path would satisfy the former while still drifting on the latter.
"""
from __future__ import annotations

import datetime
import itertools
import time
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from server._api_module import app
from server.api.shared import process_due_deadlines
from server.api import shared as api_shared
from tests.reliability_helpers import OutboxProbe

REQUIRED_POWERS = [
    "ENGLAND", "FRANCE", "GERMANY", "ITALY", "AUSTRIA", "RUSSIA", "TURKEY",
]


_telegram_seq = itertools.count(1)


def _register(client: TestClient, tag: str) -> tuple[dict, str]:
    """Register a user with a linked numeric telegram_id.

    The telegram_id is set through ``DatabaseService.set_user_telegram_id`` rather
    than the real ``POST /auth/telegram/link`` flow, which needs a one-time link
    code *and* is per-IP rate limited (`_check_link_rate_limit`) — seven users in
    one test would trip the limiter. What is under test here is the notification
    fan-out, not the linking handshake, so the fixture takes the direct route.
    """
    stamp = f"{int(time.time() * 1000000)}_{tag}_{next(_telegram_seq)}"
    telegram_id = str(abs(hash(stamp)) % 10**9)
    resp = client.post(
        "/auth/register",
        json={"email": f"notif_{stamp}@example.com", "password": "testpass123"},
    )
    if resp.status_code != 200:
        pytest.skip("Database not available for notification test")
    token = resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    user_id = int(client.get("/auth/me", headers=headers).json()["id"])
    api_shared.db_service.set_user_telegram_id(user_id, telegram_id)
    return headers, telegram_id


def _seeded_game(client: TestClient) -> tuple[str, int, list[tuple[dict, str]]]:
    """A game with all seven powers held by real users with numeric telegram_ids.

    Returns ``(game_id, numeric_row_id, [(headers, telegram_id), ...])`` ordered to
    match ``REQUIRED_POWERS``.
    """
    creator_headers, creator_tg = _register(client, "creator")
    resp = client.post(
        "/games/create",
        json={"map_name": "standard", "initial_phase": "Movement"},
        headers=creator_headers,
    )
    assert resp.status_code == 200, resp.text
    game_id = resp.json()["game_id"]

    users = [(creator_headers, creator_tg)]
    for power in REQUIRED_POWERS[1:]:
        users.append(_register(client, power))

    for power, (headers, telegram_id) in zip(REQUIRED_POWERS, users):
        resp = client.post(
            f"/games/{game_id}/join",
            json={"game_id": int(game_id), "power": power, "telegram_id": telegram_id},
            headers=headers,
        )
        assert resp.status_code == 200, f"join {power}: {resp.text}"

    listing = client.get("/games").json()["games"]
    row_id = next(int(g["id"]) for g in listing if str(g["game_id"]) == str(game_id))
    return str(game_id), row_id, users


def _recipients(probe: OutboxProbe) -> set[str]:
    """The telegram_ids queued in the server-side outbox during the probe.

    Notifications used to be a ``requests.post`` at the bot's port-8081
    server that a test could mock; now they are ``bot_outbox`` rows the bot
    pulls, so the probe reads the table instead. Same question, same answer.
    """
    return probe.recipients()


@pytest.mark.integration
@pytest.mark.database
def test_manual_and_deadline_triggers_notify_the_same_players() -> None:
    """The whole point of G3: the two triggers must not disagree about recipients."""
    client = TestClient(app)

    # --- manual trigger -------------------------------------------------
    game_id, _row_id, users = _seeded_game(client)
    caller_headers, caller_tg = users[0]
    with OutboxProbe() as mock_post:
        resp = client.post(f"/games/{game_id}/process_turn", headers=caller_headers)
        assert resp.status_code == 200, resp.text
        manual_recipients = _recipients(mock_post)

    all_telegram_ids = {tg for _h, tg in users}
    # Every player except whoever pressed the button; they have the resolution
    # in the HTTP response they just received.
    assert manual_recipients == all_telegram_ids - {caller_tg}, (
        "manual process_turn notified the wrong set of players"
    )
    assert caller_tg not in manual_recipients, "the caller was notified twice"

    # --- deadline trigger, fresh game, same shape ------------------------
    # process_due_deadlines processes every overdue game in the database, and an
    # earlier test on this xdist worker may have left one behind; its players'
    # notifications would land in the probe below. Sweeping those first was not
    # enough (CI, 2026-12-20: eight extra recipients): a game can fall due between
    # the sweep and the probe. So no other game keeps a deadline at all.
    game_id2, row_id2, users2 = _seeded_game(client)
    for other in api_shared.db_service.get_games_with_deadlines_and_active_status():
        if int(other.id) != row_id2 and other.deadline is not None:
            api_shared.db_service.update_game_deadline(int(other.id), None)
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=1)
    api_shared.db_service.update_game_deadline(row_id2, past)

    with OutboxProbe() as mock_post:
        process_due_deadlines(datetime.datetime.now(datetime.timezone.utc))
        deadline_recipients = _recipients(mock_post)

    all_telegram_ids2 = {tg for _h, tg in users2}
    # Nobody triggered this one, so nobody is excluded.
    assert deadline_recipients == all_telegram_ids2, (
        "deadline processing notified the wrong set of players"
    )

    # The comparison that would have caught the original drift: both triggers
    # reach the same *proportion* of the table — everyone who didn't cause it.
    assert len(deadline_recipients) == len(manual_recipients) + 1
    assert len(manual_recipients) == 6


@pytest.mark.integration
@pytest.mark.database
def test_manual_trigger_notifies_the_ordinary_case_not_only_game_end() -> None:
    """The specific regression: an ordinary processed turn used to notify nobody.

    `routes/games.py` only called `notify_players` inside its
    `status == "COMPLETED"` branch, so a mid-game turn was silent. A fresh game is
    nowhere near ending, so any notification here proves the ordinary path fires.
    """
    client = TestClient(app)
    game_id, _row_id, users = _seeded_game(client)
    with OutboxProbe() as mock_post:
        resp = client.post(f"/games/{game_id}/process_turn", headers=users[0][0])
        assert resp.status_code == 200, resp.text
        recipients = _recipients(mock_post)

    assert resp.json()["game_status"] != "COMPLETED", "fixture game ended unexpectedly"
    assert recipients, "an ordinary processed turn notified nobody (the G3 bug)"
    messages = mock_post.messages()
    assert any("processed" in m for m in messages), messages
    assert not any("has ended" in m for m in messages), (
        "a mid-game turn should not claim the game ended"
    )


def _pretend_reminded(row_id: int) -> None:
    """Give the game a deadline whose 10-minute reminder has already been sent."""
    deadline = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5)
    api_shared.db_service.update_game_deadline(row_id, deadline)
    assert api_shared.db_service.claim_deadline_reminder(row_id, deadline) is True


@pytest.mark.integration
@pytest.mark.database
def test_reminder_flag_is_reset_by_both_triggers() -> None:
    """A new turn must re-arm the 10-minute reminder, whichever trigger ran.

    The deadline path did this; the manual path did not, so a game processed by
    hand never sent another deadline reminder for the rest of its life. Both now
    write the next phase's deadline, which clears ``games.reminded_deadline``.
    """
    client = TestClient(app)
    game_id, row_id, users = _seeded_game(client)

    _pretend_reminded(row_id)
    with OutboxProbe():
        resp = client.post(f"/games/{game_id}/process_turn", headers=users[0][0])
    assert resp.status_code == 200, resp.text
    assert api_shared.db_service.get_game_by_id(row_id).reminded_deadline is None, (
        "manual process_turn left the reminder claimed, suppressing every future reminder"
    )


@pytest.mark.integration
@pytest.mark.database
def test_notification_failure_does_not_fail_the_turn() -> None:
    """A failure to *queue* the notification must never fail a turn already committed."""
    client = TestClient(app)
    game_id, _row_id, users = _seeded_game(client)
    before = client.get(f"/games/{game_id}/state").json()["phase"]

    with patch.object(api_shared.db_service, "enqueue_bot_notification", side_effect=OSError("db down")):
        resp = client.post(f"/games/{game_id}/process_turn", headers=users[0][0])

    assert resp.status_code == 200, resp.text
    after = client.get(f"/games/{game_id}/state").json()["phase"]
    assert after != before, "the turn did not advance despite returning 200"


@pytest.mark.integration
def test_setting_a_deadline_tells_everyone_but_the_setter_and_rearms_the_reminder() -> None:
    """F5: ``POST /games/{id}/deadline`` from the bot (``telegram_id`` in the
    body) fans out to the other players, refuses a non-member, and resets the
    10-minute reminder flag so an extended deadline gets its own reminder."""
    client = TestClient(app)
    game_id, row_id, users = _seeded_game(client)
    setter_headers, setter_tg = users[0]
    everyone = {tg for _h, tg in users}
    future = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=6)).isoformat()

    _pretend_reminded(row_id)  # the previous deadline's reminder fired
    with OutboxProbe() as probe:
        resp = client.post(
            f"/games/{game_id}/deadline",
            json={"deadline": future, "telegram_id": setter_tg},
            headers={"X-Bot-Secret": "test_bot_secret_for_tests"},
        )
        assert resp.status_code == 200, resp.text
        recipients = _recipients(probe)
        texts = probe.messages()
    assert recipients == everyone - {setter_tg}
    assert (
        f"{REQUIRED_POWERS[0]} set the deadline for game {game_id} to {api_shared.format_deadline_utc(datetime.datetime.fromisoformat(future))} (6h left)."
        " Orders in by then; the turn is processed automatically when it passes."
        " This deadline covers the current phase only."
    ) in texts
    assert api_shared.db_service.get_game_by_id(row_id).reminded_deadline is None

    # Clearing is announced too, with the opposite promise.
    with OutboxProbe() as probe:
        resp = client.post(
            f"/games/{game_id}/deadline",
            json={"deadline": None, "telegram_id": setter_tg},
            headers={"X-Bot-Secret": "test_bot_secret_for_tests"},
        )
        assert resp.status_code == 200, resp.text
        assert any("removed" in t and "by hand" in t for t in probe.messages())
    assert client.get(f"/games/{game_id}/deadline").json()["deadline"] is None

    # A registered user who is not in this game cannot set its deadline via the bot.
    _outsider_headers, outsider_tg = _register(client, "outsider")
    resp = client.post(
        f"/games/{game_id}/deadline",
        json={"deadline": future, "telegram_id": outsider_tg},
        headers={"X-Bot-Secret": "test_bot_secret_for_tests"},
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.integration
@pytest.mark.database
def test_both_triggers_snapshot_the_processed_turn() -> None:
    """The deadline-triggered path used to take no snapshot at all, unlike the
    manual `process_turn` route -- so the first turn a missed deadline advanced
    was permanently unreconstructable via `/history/{turn}` and the bot's
    `/replay`. Asserted per trigger against the same expectation, in the same
    shape as the notification comparison above, so a future change that fixes
    one path and not the other fails here.

    Both triggers still leave the game with no deadline afterwards (Track N:
    deadlines exist only when set explicitly) -- this is not a K1/N conflict,
    just two separate fixes to the same two-trigger drift.
    """
    client = TestClient(app)

    def snapshot_turns(gid: str) -> set[int]:
        return {s["turn"] for s in client.get(f"/games/{gid}/snapshots").json()["snapshots"]}

    # --- manual trigger -------------------------------------------------
    game_id, _row_id, users = _seeded_game(client)
    with OutboxProbe():
        assert client.post(f"/games/{game_id}/process_turn", headers=users[0][0]).status_code == 200
    manual_snapshots = snapshot_turns(game_id)
    manual_deadline = client.get(f"/games/{game_id}/deadline").json()["deadline"]

    # --- deadline trigger -----------------------------------------------
    game_id2, row2, users2 = _seeded_game(client)
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=1)
    api_shared.db_service.update_game_deadline(row2, past)
    with OutboxProbe():
        api_shared.process_due_deadlines(datetime.datetime.now(datetime.timezone.utc))
    deadline_snapshots = snapshot_turns(game_id2)
    deadline_deadline = client.get(f"/games/{game_id2}/deadline").json()["deadline"]

    # Turn 0 is the opening board, recorded when each game was created.
    assert manual_snapshots == {0, 1}, "the manual trigger recorded no snapshot"
    assert deadline_snapshots == {0, 1}, "the deadline trigger recorded no snapshot (K1)"
    assert manual_snapshots == deadline_snapshots, (
        f"the two triggers snapshot different turns: {manual_snapshots} vs {deadline_snapshots}"
    )
    assert manual_deadline is None
    assert deadline_deadline is None

    # And the turn is genuinely reconstructable afterwards: board and outcomes.
    # (`/history/{turn}` pairs the board *resulting from* a turn with that same
    # turn's resolution -- see the route's own docstring for the numbering.)
    turn = max(manual_snapshots)
    history = client.get(f"/games/{game_id}/history/{turn}").json()
    assert history["state"] is not None and history["phase_code"]
    assert history["resolution"] is not None, "the processed turn's outcomes were not kept"
