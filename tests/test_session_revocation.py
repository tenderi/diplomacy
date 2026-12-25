"""Sessions can be revoked (EU-M1).

Every access and refresh token carries the user's ``token_version`` as its ``tv``
claim, and a mismatch is a 401. A password reset, "log out everywhere" and
deactivation bump the version, ending every session at once. A token issued
before the claim existed counts as version 0, so sessions survive the deploy.
A refresh chain ends SESSION_MAX_AGE_DAYS after the login that started it.
"""
import itertools
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import jwt
import pytest
from fastapi.testclient import TestClient

from server._api_module import app
from server.api.routes import auth
from server.api.shared import db_service
from tests.conftest import _get_db_url

pytestmark = [pytest.mark.unit, pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")]

_seq = itertools.count()


@pytest.fixture
def client() -> TestClient:
    auth.reset_rate_limits()
    return TestClient(app)


def _register(client: TestClient) -> Dict[str, Any]:
    email = f"revoke_{int(time.time() * 1000)}_{next(_seq)}@example.com"
    resp = client.post("/auth/register", json={"email": email, "password": "oldpass123"})
    assert resp.status_code == 200
    return {"email": email, **resp.json()}


def _me(client: TestClient, access: str) -> int:
    return client.get("/auth/me", headers={"Authorization": f"Bearer {access}"}).status_code


def _refresh(client: TestClient, refresh: str) -> int:
    return client.post("/auth/refresh", json={"refresh_token": refresh}).status_code


def test_a_password_reset_revokes_old_access_and_refresh_tokens(client: TestClient) -> None:
    acct = _register(client)
    assert _me(client, acct["access_token"]) == 200
    reset = db_service.create_password_reset_token(acct["user"]["id"], ttl_minutes=60)
    resp = client.post("/auth/reset_password", json={"token": reset, "new_password": "newpass456"})
    assert resp.status_code == 200
    assert _me(client, acct["access_token"]) == 401
    assert _refresh(client, acct["refresh_token"]) == 401
    login = client.post("/auth/login", json={"email": acct["email"], "password": "newpass456"})
    assert login.status_code == 200
    assert _me(client, login.json()["access_token"]) == 200
    assert _refresh(client, login.json()["refresh_token"]) == 200


def test_logout_all_revokes_every_session_and_a_new_login_works(client: TestClient) -> None:
    acct = _register(client)
    other = client.post("/auth/login", json={"email": acct["email"], "password": "oldpass123"}).json()
    resp = client.post("/auth/logout_all", headers={"Authorization": f"Bearer {acct['access_token']}"})
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "message": "Logged out on every device."}
    for session in (acct, other):
        assert _me(client, session["access_token"]) == 401
        assert _refresh(client, session["refresh_token"]) == 401
    # Revoked tokens fail on the dependency-guarded routes too, not just /auth/me.
    bearer = {"Authorization": f"Bearer {acct['access_token']}"}
    assert client.get(f"/users/{acct['user']['id']}/games", headers=bearer).status_code == 401
    fresh = client.post("/auth/login", json={"email": acct["email"], "password": "oldpass123"}).json()
    assert _me(client, fresh["access_token"]) == 200


def test_logout_all_requires_a_bearer_token(client: TestClient) -> None:
    assert client.post("/auth/logout_all").status_code == 401


def test_a_refreshed_token_carries_the_current_version(client: TestClient) -> None:
    acct = _register(client)
    db_service.bump_token_version(acct["user"]["id"])
    login = client.post("/auth/login", json={"email": acct["email"], "password": "oldpass123"}).json()
    refreshed = client.post("/auth/refresh", json={"refresh_token": login["refresh_token"]}).json()
    assert jwt.decode(refreshed["access_token"], auth.JWT_SECRET, algorithms=[auth.JWT_ALGORITHM])["tv"] == 1
    assert _me(client, refreshed["access_token"]) == 200


def _legacy(user_id: int, token_type: str) -> str:
    """A token as issued before EU-M1: no ``tv`` and no ``auth_time``."""
    payload = {"sub": str(user_id), "exp": datetime.now(timezone.utc) + timedelta(minutes=5), "type": token_type}
    return jwt.encode(payload, auth.JWT_SECRET, algorithm=auth.JWT_ALGORITHM)


def test_a_token_without_the_claim_works_while_the_version_is_zero(client: TestClient) -> None:
    acct = _register(client)
    uid = acct["user"]["id"]
    assert _me(client, _legacy(uid, "access")) == 200
    assert _refresh(client, _legacy(uid, "refresh")) == 200
    db_service.bump_token_version(uid)
    assert _me(client, _legacy(uid, "access")) == 401
    assert _refresh(client, _legacy(uid, "refresh")) == 401


def test_deactivation_bumps_the_version(client: TestClient) -> None:
    acct = _register(client)
    uid = acct["user"]["id"]
    db_service.set_user_active(uid, False)
    db_service.set_user_active(uid, True)
    assert db_service.get_user_by_id(uid).token_version == 1
    assert _me(client, acct["access_token"]) == 401


def test_the_refresh_chain_ends_thirty_days_after_login(client: TestClient) -> None:
    acct = _register(client)
    uid = acct["user"]["id"]
    started = int(time.time()) - auth.SESSION_MAX_AGE_DAYS * 86400 - 60
    old = auth._create_refresh_token(uid, 0, auth_time=started)
    resp = client.post("/auth/refresh", json={"refresh_token": old})
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Session expired: log in again"
    recent = auth._create_refresh_token(uid, 0, auth_time=started + 3600)
    refreshed = client.post("/auth/refresh", json={"refresh_token": recent}).json()
    claims = jwt.decode(refreshed["refresh_token"], auth.JWT_SECRET, algorithms=[auth.JWT_ALGORITHM])
    assert claims["auth_time"] == started + 3600


def test_bumping_an_unknown_user_raises() -> None:
    with pytest.raises(ValueError, match="User 2147483646 not found"):
        db_service.bump_token_version(2147483646)
