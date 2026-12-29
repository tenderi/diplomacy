"""Weekly deadline schedules through the API: ``POST /games/{id}/deadline/schedule``,
``GET /games/{id}/deadline``, arming when the game fills, and re-arming after
every processed turn."""
from __future__ import annotations

import itertools
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from server._api_module import app
from server.api import shared as api_shared
from server.deadline_schedule import parse_schedule
from tests.reliability_helpers import OutboxProbe

pytestmark = [pytest.mark.integration, pytest.mark.database]

POWERS = ["AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"]
_seq = itertools.count(1)


def _register(client: TestClient, tag: str) -> dict:
    stamp = f"{int(time.time() * 1000000)}_{tag}_{next(_seq)}"
    resp = client.post(
        "/auth/register", json={"email": f"dls_{stamp}@example.com", "password": "testpass123"}
    )
    if resp.status_code != 200:
        pytest.skip("Database not available for deadline-schedule test")
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _game(client: TestClient, seated: list[str], **create: object) -> tuple[str, dict[str, dict]]:
    """A game FRANCE's user created, with ``seated`` powers joined."""
    users = {p: _register(client, p) for p in POWERS}
    resp = client.post("/games/create", json={"map_name": "standard", **create}, headers=users["FRANCE"])
    assert resp.status_code == 200, resp.text
    game_id = str(resp.json()["game_id"])
    for power in seated:
        r = client.post(f"/games/{game_id}/join", json={"power": power}, headers=users[power])
        assert r.status_code == 200, f"join {power}: {r.text}"
    return game_id, users


def _deadline(client: TestClient, game_id: str) -> datetime | None:
    raw = client.get(f"/games/{game_id}/deadline").json()["deadline"]
    return datetime.fromisoformat(raw).replace(tzinfo=timezone.utc) if raw else None


def _expected(text: str, tz: str = "UTC") -> set[datetime]:
    """The slot a phase armed around now gets (two readings, in case a slot
    boundary falls between computing it here and in the API)."""
    sched = parse_schedule(text, tz)
    now = datetime.now(timezone.utc)
    return {sched.next_deadline(now), sched.next_deadline(now + timedelta(seconds=5))}


def test_setting_a_schedule_on_a_started_game_arms_the_next_slot_and_tells_the_others():
    client = TestClient(app)
    game_id, users = _game(client, POWERS)
    with patch("server.api.routes.games.notify_players") as notify:
        resp = client.post(
            f"/games/{game_id}/deadline/schedule",
            json={"schedule": "Mon,Wed,Fri 16:00", "timezone": "Europe/Helsinki"},
            headers=users["ITALY"],
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["schedule"] == {
        "timezone": "Europe/Helsinki",
        "slots": [
            {"day": "MON", "time": "16:00"},
            {"day": "WED", "time": "16:00"},
            {"day": "FRI", "time": "16:00"},
        ],
        "description": "Mon, Wed, Fri at 16:00 (Europe/Helsinki)",
    }
    armed = datetime.fromisoformat(body["deadline"])
    assert armed in _expected("Mon,Wed,Fri 16:00", "Europe/Helsinki")
    assert _deadline(client, game_id) == armed
    assert client.get(f"/games/{game_id}/deadline").json()["schedule"] == body["schedule"]
    text = notify.call_args[0][1]
    assert text.startswith(
        f"Game {game_id}'s deadlines are now Mon, Wed, Fri at 16:00 (Europe/Helsinki). "
        f"This phase's deadline: "
    )
    assert "Europe/Helsinki)." in text


def test_a_schedule_set_before_the_game_fills_arms_when_the_last_seat_is_taken():
    client = TestClient(app)
    game_id, users = _game(client, POWERS[:-1])
    resp = client.post(
        f"/games/{game_id}/deadline/schedule", json={"schedule": "daily 12:00"}, headers=users["FRANCE"]
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["deadline"] is None
    assert _deadline(client, game_id) is None

    with patch("server.api.shared.notify_user") as notify, patch("server.api.shared.post_to_game_group") as group, \
            patch.object(api_shared.db_service, "get_player_powers_by_telegram_id", return_value={"111": ["TURKEY"]}):
        r = client.post(f"/games/{game_id}/join", json={"power": "TURKEY"}, headers=users["TURKEY"])
    assert r.status_code == 200, r.text
    assert _deadline(client, game_id) in _expected("daily 12:00")
    started = [c[0][1] for c in notify.call_args_list if "has started!" in c[0][1]]
    assert len(started) == 1
    # EZ5: the group post carries the same first deadline the DM does.
    first = started[0].split("orders are due.", 1)[1]
    assert first.startswith(" First deadline: ") and first.endswith(".")
    assert group.call_args[0][1] == (
        f"🎮 Game {game_id} is full -- the game has begun! Orders go to me in private.{first}"
    )
    assert started[0].startswith(f"Game {game_id} has started! You play TURKEY. It is Spring 1901 movement: orders are due. First deadline: ")


def test_a_schedule_given_at_creation_arms_when_the_game_fills():
    client = TestClient(app)
    game_id, users = _game(client, POWERS[:-1], deadline_schedule="sat 10:00", deadline_timezone="UTC")
    assert client.get(f"/games/{game_id}/deadline").json()["schedule"]["description"] == "Sat at 10:00 (UTC)"
    assert _deadline(client, game_id) is None
    client.post(f"/games/{game_id}/join", json={"power": "TURKEY"}, headers=users["TURKEY"])
    assert _deadline(client, game_id) in _expected("sat 10:00")


def test_create_refuses_an_unreadable_schedule():
    client = TestClient(app)
    headers = _register(client, "creator")
    resp = client.post(
        "/games/create", json={"map_name": "standard", "deadline_schedule": "someday 16:00"}, headers=headers
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "'someday' is not a day of the week; use Mon, Tue, ... Sun."


def test_every_processed_turn_arms_the_next_slot_and_says_when():
    client = TestClient(app)
    game_id, users = _game(client, POWERS)
    client.post(f"/games/{game_id}/deadline/schedule", json={"schedule": "daily 12:00"}, headers=users["FRANCE"])
    # Pull this phase's deadline into the past, as if the slot had arrived.
    api_shared.db_service.update_game_deadline(int(game_id), datetime.now(timezone.utc) - timedelta(minutes=1))

    # One player with Telegram linked, to read the DM back from the outbox.
    telegram_id = str(900_000_000 + int(game_id))
    france_id = int(client.get("/auth/me", headers=users["FRANCE"]).json()["id"])
    api_shared.db_service.set_user_telegram_id(france_id, telegram_id)

    with OutboxProbe() as probe:
        api_shared.process_due_deadlines(datetime.now(timezone.utc))

    assert client.get(f"/games/{game_id}/state").json()["phase"] == "F1901M"
    armed = _deadline(client, game_id)
    assert armed in _expected("daily 12:00")
    assert probe.by_recipient()[telegram_id] == [
        f"The turn has been processed for game {game_id} because its deadline passed. "
        "Orders are due for Fall 1901 movement.\nYour results for Spring 1901 movement:\n"
        "No orders, so F BRE, A MAR and A PAR held.\n"
        "AUSTRIA, ENGLAND, GERMANY, ITALY, RUSSIA and TURKEY had not ordered: their units held.\n"
        f"Next deadline: {api_shared.format_deadline_utc(armed)}."
    ]


def test_without_a_schedule_a_processed_turn_still_leaves_no_deadline():
    client = TestClient(app)
    game_id, users = _game(client, POWERS)
    api_shared.db_service.update_game_deadline(int(game_id), datetime.now(timezone.utc) - timedelta(minutes=1))
    telegram_id = str(900_000_000 + int(game_id))
    france_id = int(client.get("/auth/me", headers=users["FRANCE"]).json()["id"])
    api_shared.db_service.set_user_telegram_id(france_id, telegram_id)
    posted: list[str] = []
    with patch.object(api_shared, "_post_turn_to_channel", lambda g, text, *_a: posted.append(text) if str(g) == game_id else None):
        # process_due_deadlines sweeps every due game in the database, so the
        # group post is filtered to this game: other tests' leftover games must
        # not leak into the assertion.
        with OutboxProbe() as probe:
            api_shared.process_due_deadlines(datetime.now(timezone.utc))
    assert client.get(f"/games/{game_id}/state").json()["phase"] == "F1901M"
    assert _deadline(client, game_id) is None
    # BE1: the spent deadline is said to be gone, in the DM and the group post.
    assert probe.by_recipient()[telegram_id] == [
        f"The turn has been processed for game {game_id} because its deadline passed. "
        "Send your orders for Fall 1901 movement.\nYour results for Spring 1901 movement:\n"
        "No orders, so F BRE, A MAR and A PAR held.\n"
        "AUSTRIA, ENGLAND, GERMANY, ITALY, RUSSIA and TURKEY had not ordered: their units held.\n"
        "\nNo deadline is set for Fall 1901 movement. "
        f"To set one, use /deadline {game_id} <hours> (or /deadline {game_id} schedule ...)."
    ]
    assert posted == [
        "The turn has been processed because its deadline passed. Fall 1901 movement: send your new orders to me in private.\n"
        "AUSTRIA, ENGLAND, FRANCE, GERMANY, ITALY, RUSSIA and TURKEY had not ordered: their units held."
        "\n\nNo deadline is set for Fall 1901 movement. "
        f"A player can set one from the game menu in a private chat with the bot (/game {game_id})."
    ]


def test_removing_the_schedule_keeps_the_current_deadline():
    client = TestClient(app)
    game_id, users = _game(client, POWERS)
    armed = client.post(
        f"/games/{game_id}/deadline/schedule", json={"schedule": "daily 12:00"}, headers=users["FRANCE"]
    ).json()["deadline"]
    resp = client.post(f"/games/{game_id}/deadline/schedule", json={"schedule": None}, headers=users["ENGLAND"])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "ok", "schedule": None, "deadline": None}
    assert client.get(f"/games/{game_id}/deadline").json()["schedule"] is None
    assert _deadline(client, game_id) == datetime.fromisoformat(armed).replace(tzinfo=timezone.utc)


def test_only_players_may_set_a_schedule():
    client = TestClient(app)
    game_id, _users = _game(client, ["FRANCE"])
    outsider = _register(client, "outsider")
    resp = client.post(f"/games/{game_id}/deadline/schedule", json={"schedule": "mon 16:00"}, headers=outsider)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "You are not a player in this game."


def test_an_unreadable_schedule_is_refused_and_nothing_changes():
    client = TestClient(app)
    game_id, users = _game(client, ["FRANCE"])
    resp = client.post(
        f"/games/{game_id}/deadline/schedule",
        json={"schedule": "mon 16:00", "timezone": "Mars/Olympus"},
        headers=users["FRANCE"],
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "Unknown timezone 'Mars/Olympus'; use an IANA name such as UTC or Europe/Helsinki."
    )
    assert client.get(f"/games/{game_id}/deadline").json()["schedule"] is None


def test_an_unknown_game_is_404():
    client = TestClient(app)
    headers = _register(client, "nogame")
    resp = client.post("/games/99999999/deadline/schedule", json={"schedule": "mon 16:00"}, headers=headers)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Game not found"


def test_deadline_is_returned_as_aware_utc_so_a_browser_does_not_read_it_as_local_time():
    client = TestClient(app)
    game_id, _ = _game(client, POWERS[:-1])
    api_shared.db_service.update_game_deadline(int(game_id), datetime(2031, 3, 4, 18, 30, 0))
    assert client.get(f"/games/{game_id}/deadline").json()["deadline"] == "2031-03-04T18:30:00+00:00"
