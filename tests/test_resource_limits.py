"""EU-M2: what one account may create or render -- unfinished games, creation rate,
sandbox requests per minute."""
from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from persistence.database import GameModel
from server._api_module import app
from server.api.routes import auth as auth_routes
from server.api.routes import games as games_routes
from server.api.routes import sandbox as sandbox_routes
from server.api.shared import db_service
from tests.conftest import _get_db_url

db = pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
BOT = {"X-Bot-Secret": "test_bot_secret_for_tests"}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _user(client: TestClient, prefix: str) -> dict[str, str]:
    email = f"{prefix}_{time.time_ns()}@example.com"
    reg = client.post("/auth/register", json={"email": email, "password": "testpass123"})
    assert reg.status_code == 200, reg.text
    return {"Authorization": f"Bearer {reg.json()['access_token']}"}


def _create(client: TestClient, headers: dict[str, str], **body: Any) -> Any:
    return client.post("/games/create", json={"map_name": "standard", **body}, headers=headers)


def _finish(game_id: str) -> None:
    with db_service.session_factory() as session:
        session.query(GameModel).filter_by(id=int(game_id)).update({"status": "completed"})
        session.commit()


@pytest.fixture
def small_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(games_routes, "MAX_UNFINISHED_GAMES_PER_CREATOR", 2)


@db
@pytest.mark.database
def test_a_creator_at_the_cap_is_refused_and_finishing_a_game_frees_a_slot(
    client: TestClient, small_caps: None
) -> None:
    h = _user(client, "cap")
    first = _create(client, h)
    assert first.status_code == 200, first.text
    assert _create(client, h).status_code == 200

    refused = _create(client, h)

    assert refused.status_code == 429
    assert refused.json()["detail"] == (
        "You already run 2 unfinished games: finish or end one before creating another."
    )
    _finish(first.json()["game_id"])
    assert _create(client, h).status_code == 200


@db
@pytest.mark.database
def test_the_cap_is_per_creator_and_exempts_the_bots_demo_games(client: TestClient, small_caps: None) -> None:
    other = _user(client, "cap_b")
    tg = str(time.time_ns())
    assert _bot_create(client, tg).status_code == 200
    assert _bot_create(client, tg).status_code == 200

    assert _create(client, other).status_code == 200
    # The bot's demos neither count nor are blocked at the cap.
    for _ in range(3):
        assert _bot_create(client, tg, map_name="demo", dummy_powers=["AUSTRIA"]).status_code == 200
    assert _bot_create(client, tg).status_code == 429
    # A bare bot secret has no creator to count against.
    assert client.post("/games/create", json={"map_name": "standard"}, headers=BOT).status_code == 200


def _bot_create(client: TestClient, telegram_id: str, **body: Any) -> Any:
    client.post("/users/persistent_register", json={"telegram_id": telegram_id}, headers=BOT)
    return client.post("/games/create", json={"telegram_id": telegram_id, **body}, headers=BOT)


@db
@pytest.mark.database
def test_a_web_user_asking_for_a_demo_is_capped(client: TestClient, small_caps: None) -> None:
    h = _user(client, "webdemo")
    demo = {"map_name": "demo", "dummy_powers": ["AUSTRIA"]}
    assert _create(client, h, **demo).status_code == 200
    assert _create(client, h, **demo).status_code == 200

    refused = _create(client, h, **demo)

    assert refused.status_code == 429
    assert refused.json()["detail"].startswith("You already run 2 unfinished games")


@db
@pytest.mark.database
def test_refused_creations_do_not_use_up_the_hourly_rate(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(games_routes, "GAME_CREATE_RATE_MAX", 2)
    h = _user(client, "badreq")
    for _ in range(3):
        assert _create(client, h, power="NOPE").status_code == 400
    assert _create(client, h).status_code == 200


@db
@pytest.mark.database
def test_game_creation_rate_limit_trips_and_resets(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(games_routes, "GAME_CREATE_RATE_MAX", 2)
    monkeypatch.setattr(games_routes, "MAX_UNFINISHED_GAMES_PER_CREATOR", 100)
    h = _user(client, "rate")
    assert _create(client, h).status_code == 200
    assert _create(client, h).status_code == 200

    refused = _create(client, h)

    assert refused.status_code == 429
    assert refused.json()["detail"] == "You have created 2 games in the last hour: please try again later."
    assert int(refused.headers["Retry-After"]) > 0
    real = time.time()
    monkeypatch.setattr(auth_routes.time, "time", lambda: real + games_routes.GAME_CREATE_RATE_WINDOW + 5)
    assert _create(client, h).status_code == 200


@pytest.mark.unit
def test_sandbox_map_and_adjudicate_are_limited_per_caller_and_reset(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox_routes, "SANDBOX_MAP_RATE_MAX", 2)
    monkeypatch.setattr(sandbox_routes, "SANDBOX_ADJUDICATE_RATE_MAX", 1)
    state = client.post("/sandbox/start", json={}, headers=BOT).json()["state"]
    body = {"state": state, "orders": {}}

    for _ in range(2):
        assert client.post("/sandbox/map", json=body, headers=BOT).status_code == 200
    limited = client.post("/sandbox/map", json=body, headers=BOT)

    assert limited.status_code == 429
    assert limited.json()["detail"] == "Too many sandbox requests: wait a moment and try again."
    # adjudicate has its own budget
    assert client.post("/sandbox/adjudicate", json=body, headers=BOT).status_code == 200
    assert client.post("/sandbox/adjudicate", json=body, headers=BOT).status_code == 429
    real = time.time()
    monkeypatch.setattr(auth_routes.time, "time", lambda: real + sandbox_routes.SANDBOX_RATE_WINDOW + 1)
    assert client.post("/sandbox/map", json=body, headers=BOT).status_code == 200


@db
@pytest.mark.database
def test_sandbox_budget_is_per_user(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_routes, "SANDBOX_MAP_RATE_MAX", 1)
    a, b = _user(client, "sb_a"), _user(client, "sb_b")
    state = client.post("/sandbox/start", json={}, headers=a).json()["state"]
    body = {"state": state, "orders": {}}

    assert client.post("/sandbox/map", json=body, headers=a).status_code == 200
    assert client.post("/sandbox/map", json=body, headers=a).status_code == 429
    assert client.post("/sandbox/map", json=body, headers=b).status_code == 200
