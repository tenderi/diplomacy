"""
Tests for auth routes: register, login, refresh, me, link_code, telegram/link.
Also tests game routes using Bearer token (join, set_orders).
"""
from tests.bot_client import BotTestClient
import os
import time
import pytest

from tests.table_helpers import fill_with_dummies

try:
    from dotenv import load_dotenv
    _root = os.path.join(os.path.dirname(__file__), "..")
    _env = os.path.join(_root, ".env")
    if os.path.exists(_env):
        load_dotenv(_env)
except ImportError:
    pass


def _get_db_url():
    return os.environ.get("SQLALCHEMY_DATABASE_URL") or os.environ.get("DIPLOMACY_DATABASE_URL")


def _unique_email(prefix="auth"):
    """Return a unique email for tests to avoid duplicate-key conflicts."""
    return f"{prefix}_{int(time.time() * 1000)}@example.com"


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from server._api_module import app
    return BotTestClient(app)


_BOT = {"X-Bot-Secret": os.environ["DIPLOMACY_BOT_SECRET"]}


def _skip_if_no_db():
    if not _get_db_url():
        pytest.skip("Database URL not configured (SQLALCHEMY_DATABASE_URL)")




def test_register_and_login(client):
    """Register with email/password then login returns tokens and user."""
    _skip_if_no_db()
    email = _unique_email("register")
    password = "testpass123"

    reg = client.post("/auth/register", json={
        "email": email,
        "password": password,
    })
    assert reg.status_code == 200
    data = reg.json()
    # Shape expected by browser frontend (AuthContext)
    assert "access_token" in data
    assert "refresh_token" in data
    assert "user" in data
    assert data["user"]["email"] == email
    assert "password" not in str(data)

    login = client.post("/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    login_data = login.json()
    assert "access_token" in login_data
    assert login_data["user"]["email"] == email


def test_register_duplicate_email(client):
    """Registering same email twice returns 400."""
    _skip_if_no_db()
    email = _unique_email("dup")
    client.post("/auth/register", json={"email": email, "password": "pass12345"})
    reg2 = client.post("/auth/register", json={"email": email, "password": "other12345"})
    assert reg2.status_code == 400


def test_register_invalid_email_format(client):
    """Register with invalid email returns 400."""
    _skip_if_no_db()
    resp = client.post("/auth/register", json={"email": "not-an-email", "password": "pass12345"})
    assert resp.status_code == 400
    assert "email" in (resp.json().get("detail") or "").lower()


def test_register_short_password(client):
    """Register with password < 8 chars returns 422 with a readable detail (for frontend)."""
    _skip_if_no_db()
    resp = client.post("/auth/register", json={"email": _unique_email("short"), "password": "short"})
    assert resp.status_code == 422
    data = resp.json()
    assert data["detail"][0]["loc"] == ["body", "password"]
    assert data["detail"][0]["msg"].endswith("Password must be at least 8 characters")


def test_login_nonexistent_email(client):
    """Login with unknown email returns 401."""
    _skip_if_no_db()
    resp = client.post("/auth/login", json={"email": "nobody@example.com", "password": "pass12345"})
    assert resp.status_code == 401


def test_login_wrong_password(client):
    """Login with wrong password returns 401."""
    _skip_if_no_db()
    email = _unique_email("wrongpw")
    client.post("/auth/register", json={"email": email, "password": "pass12345"})
    resp = client.post("/auth/login", json={"email": email, "password": "wrongpassword"})
    assert resp.status_code == 401


def test_token_oauth2_endpoint(client):
    """POST /auth/token (OAuth2 form) works with username=email and password."""
    _skip_if_no_db()
    email = _unique_email("token")
    password = "pass12345"
    client.post("/auth/register", json={"email": email, "password": password})
    resp = client.post(
        "/auth/token",
        data={"username": email, "password": password},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 200
    assert "access_token" in resp.json()


def test_token_oauth2_invalid(client):
    """POST /auth/token with wrong password returns 401."""
    _skip_if_no_db()
    email = _unique_email("token_inv")
    client.post("/auth/register", json={"email": email, "password": "pass12345"})
    resp = client.post(
        "/auth/token",
        data={"username": email, "password": "wrong"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 401


def test_refresh_invalid_token(client):
    """POST /auth/refresh with invalid token returns 401."""
    _skip_if_no_db()
    resp = client.post("/auth/refresh", json={"refresh_token": "invalid-token"})
    assert resp.status_code == 401


def test_unlink_when_not_linked(client):
    """POST /auth/me/unlink_telegram when no Telegram linked returns 200 with message."""
    _skip_if_no_db()
    reg = client.post("/auth/register", json={
        "email": _unique_email("unlink_none"),
        "password": "pass12345",
    })
    assert reg.status_code == 200
    token = reg.json()["access_token"]
    unlink = client.post("/auth/me/unlink_telegram", headers={"Authorization": f"Bearer {token}"})
    assert unlink.status_code == 200
    assert unlink.json() == {"status": "ok", "message": "No Telegram linked."}


def test_reset_password_invalid_token(client):
    """POST /auth/reset_password with invalid token returns 400."""
    _skip_if_no_db()
    resp = client.post("/auth/reset_password", json={"token": "invalid", "new_password": "newpass123"})
    assert resp.status_code == 400


def test_reset_password_short_password(client):
    """POST /auth/reset_password with short password returns 422."""
    _skip_if_no_db()
    resp = client.post("/auth/reset_password", json={"token": "sometoken", "new_password": "short"})
    assert resp.status_code == 422


def test_forgot_password_invalid_email_still_200(client):
    """POST /auth/forgot_password with invalid email still returns 200 (no enumeration)."""
    _skip_if_no_db()
    resp = client.post("/auth/forgot_password", json={"email": "not-an-email"})
    assert resp.status_code == 200
    assert "message" in resp.json()


def test_forgot_password_with_base_url_no_dev_link(client):
    """POST /auth/forgot_password with base_url set but no DEV_SHOW_RESET_LINK (covers _send else branch)."""
    _skip_if_no_db()
    email = _unique_email("forgot_no_dev")
    client.post("/auth/register", json={"email": email, "password": "pass12345"})
    saved = os.environ.pop("DIPLOMACY_DEV_SHOW_RESET_LINK", None)
    os.environ["DIPLOMACY_PASSWORD_RESET_BASE_URL"] = "http://test.example.com"
    try:
        resp = client.post("/auth/forgot_password", json={"email": email})
        assert resp.status_code == 200
        assert "message" in resp.json()
        assert "reset_link" not in resp.json()
    finally:
        if saved is not None:
            os.environ["DIPLOMACY_DEV_SHOW_RESET_LINK"] = saved
        os.environ.pop("DIPLOMACY_PASSWORD_RESET_BASE_URL", None)


def test_telegram_link_already_linked_to_other_account(client):
    """POST /auth/telegram/link when telegram_id already linked to another user returns 409."""
    _skip_if_no_db()
    # User A registers and gets link code
    reg_a = client.post("/auth/register", json={"email": _unique_email("link_a"), "password": "pass12345"})
    token_a = reg_a.json()["access_token"]
    code_resp = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token_a}"})
    code = code_resp.json()["code"]
    tg_id = f"tg_409_{int(time.time() * 1000)}"
    client.post("/auth/telegram/link", json={"telegram_id": tg_id, "code": code}, headers=_BOT)
    # User B registers and gets link code
    reg_b = client.post("/auth/register", json={"email": _unique_email("link_b"), "password": "pass12345"})
    token_b = reg_b.json()["access_token"]
    code_resp_b = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token_b}"})
    code_b = code_resp_b.json()["code"]
    # Try to link same telegram_id to user B -> 409
    resp = client.post("/auth/telegram/link", json={"telegram_id": tg_id, "code": code_b}, headers=_BOT)
    assert resp.status_code == 409


def test_telegram_link_already_linked_same_user(client):
    """POST /auth/telegram/link when telegram already linked to same user returns 200."""
    _skip_if_no_db()
    reg = client.post("/auth/register", json={"email": _unique_email("link_same"), "password": "pass12345"})
    token = reg.json()["access_token"]
    code_resp = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token}"})
    code = code_resp.json()["code"]
    tg_id = f"tg_same_{int(time.time() * 1000)}"
    client.post("/auth/telegram/link", json={"telegram_id": tg_id, "code": code}, headers=_BOT)
    # Call link again with same code (consumed) would fail; use new code
    code_resp2 = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token}"})
    code2 = code_resp2.json()["code"]
    resp = client.post("/auth/telegram/link", json={"telegram_id": tg_id, "code": code2}, headers=_BOT)
    assert resp.status_code == 200
    assert "already linked" in resp.json().get("message", "").lower()


def test_me_requires_auth(client):
    """GET /auth/me without Bearer returns 401."""
    _skip_if_no_db()
    resp = client.get("/auth/me")
    assert resp.status_code == 401


def test_me_with_bearer(client):
    """GET /auth/me with valid token returns user."""
    _skip_if_no_db()
    reg = client.post("/auth/register", json={
        "email": _unique_email("me"),
        "password": "pass12345",
    })
    assert reg.status_code == 200
    token = reg.json()["access_token"]
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["email"] == reg.json()["user"]["email"]
    assert me.json().get("telegram_linked") is False


def test_link_code_and_telegram_link(client):
    """Create link code with Bearer, then consume with telegram/link; me shows telegram_linked."""
    _skip_if_no_db()
    reg = client.post("/auth/register", json={
        "email": _unique_email("link"),
        "password": "pass12345",
    })
    assert reg.status_code == 200
    token = reg.json()["access_token"]

    code_resp = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token}"})
    assert code_resp.status_code == 200
    code_data = code_resp.json()
    assert "code" in code_data
    code = code_data["code"]

    telegram_id = f"tg_{int(time.time() * 1000)}"
    link_resp = client.post("/auth/telegram/link", json={
        "telegram_id": telegram_id,
        "code": code,
    }, headers=_BOT)
    assert link_resp.status_code == 200

    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json().get("telegram_linked") is True
    assert me.json().get("telegram_id") == telegram_id


def test_unlink_telegram(client):
    """POST /auth/me/unlink_telegram with Bearer clears telegram_id; /auth/me shows telegram_linked false."""
    _skip_if_no_db()
    reg = client.post("/auth/register", json={
        "email": _unique_email("unlink"),
        "password": "pass12345",
    })
    assert reg.status_code == 200
    token = reg.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    code_resp = client.post("/auth/me/link_code", headers=headers)
    assert code_resp.status_code == 200
    code = code_resp.json()["code"]
    tg_id = f"tg_unlink_{int(time.time() * 1000)}"
    client.post("/auth/telegram/link", json={"telegram_id": tg_id, "code": code}, headers=_BOT)
    me_before = client.get("/auth/me", headers=headers)
    assert me_before.json().get("telegram_linked") is True

    unlink_resp = client.post("/auth/me/unlink_telegram", headers=headers)
    assert unlink_resp.status_code == 200
    assert unlink_resp.json()["status"] == "ok"

    me_after = client.get("/auth/me", headers=headers)
    assert me_after.status_code == 200
    assert me_after.json().get("telegram_linked") is False
    assert me_after.json().get("telegram_id") is None


def test_telegram_link_invalid_code(client):
    """POST /auth/telegram/link with bad code returns 400."""
    _skip_if_no_db()
    resp = client.post("/auth/telegram/link", json={
        "telegram_id": "123",
        "code": "000000",
    }, headers=_BOT)
    assert resp.status_code == 400


def test_link_rate_limit_is_per_telegram_user(client):
    """One user's wrong codes must not block another user's link (every call comes from the bot)."""
    _skip_if_no_db()
    token = client.post("/auth/register", json={
        "email": _unique_email("linkrl"), "password": "pass12345",
    }).json()["access_token"]
    code = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token}"}).json()["code"]
    a, b = f"tg_a_{int(time.time() * 1000)}", f"tg_b_{int(time.time() * 1000)}"
    for _ in range(5):
        r = client.post("/auth/telegram/link", json={"telegram_id": a, "code": "000000"}, headers=_BOT)
        assert r.status_code == 400
    # A is now limited ...
    r = client.post("/auth/telegram/link", json={"telegram_id": a, "code": code}, headers=_BOT)
    assert r.status_code == 429
    # ... but B links with the correct code.
    r = client.post("/auth/telegram/link", json={"telegram_id": b, "code": code}, headers=_BOT)
    assert r.status_code == 200


def test_refresh_token(client):
    """POST /auth/refresh with refresh_token returns new tokens."""
    _skip_if_no_db()
    reg = client.post("/auth/register", json={
        "email": _unique_email("refresh"),
        "password": "pass12345",
    })
    assert reg.status_code == 200
    refresh_token = reg.json()["refresh_token"]

    ref = client.post("/auth/refresh", json={"refresh_token": refresh_token})
    assert ref.status_code == 200
    assert "access_token" in ref.json()


def test_join_with_bearer(client):
    """Join a game using Bearer token (no telegram_id)."""
    _skip_if_no_db()
    reg = client.post("/auth/register", json={
        "email": _unique_email("join"),
        "password": "pass12345",
    })
    assert reg.status_code == 200
    token = reg.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    create = client.post("/games/create", json={"map_name": "standard", "initial_phase": "Movement"}, headers=headers)
    assert create.status_code == 200
    game_id = int(create.json()["game_id"])

    join = client.post(
        f"/games/{game_id}/join",
        json={"game_id": game_id, "power": "FRANCE"},
        headers=headers,
    )
    assert join.status_code == 200
    assert join.json().get("status") in ("ok", "already_joined")


def test_forgot_password_and_reset(client):
    """POST /auth/forgot_password then /auth/reset_password with token allows new login."""
    _skip_if_no_db()
    email = _unique_email("forgot")
    password = "oldpass123"
    reg = client.post("/auth/register", json={"email": email, "password": password})
    assert reg.status_code == 200

    forgot = client.post("/auth/forgot_password", json={"email": email})
    assert forgot.status_code == 200
    # In tests we don't have email; get token from db or from dev response
    # Backend doesn't return token in prod. So we need to create token via internal API or DB.
    # Alternative: have backend in test return reset_link when env DIPLOMACY_DEV_SHOW_RESET_LINK=1
    import os
    os.environ["DIPLOMACY_DEV_SHOW_RESET_LINK"] = "1"
    os.environ["DIPLOMACY_PASSWORD_RESET_BASE_URL"] = "http://localhost:5173"
    try:
        forgot2 = client.post("/auth/forgot_password", json={"email": email})
        assert forgot2.status_code == 200
        data = forgot2.json()
        reset_link = data.get("reset_link")
        assert reset_link and "token=" in reset_link
        token = reset_link.split("token=")[1].split("&")[0]
    finally:
        os.environ.pop("DIPLOMACY_DEV_SHOW_RESET_LINK", None)
        os.environ.pop("DIPLOMACY_PASSWORD_RESET_BASE_URL", None)

    reset = client.post("/auth/reset_password", json={"token": token, "new_password": "newpass123"})
    assert reset.status_code == 200

    login_old = client.post("/auth/login", json={"email": email, "password": password})
    assert login_old.status_code == 401
    login_new = client.post("/auth/login", json={"email": email, "password": "newpass123"})
    assert login_new.status_code == 200


def test_set_orders_with_bearer(client):
    """Set orders using Bearer token (no telegram_id)."""
    _skip_if_no_db()
    reg = client.post("/auth/register", json={
        "email": _unique_email("orders"),
        "password": "pass12345",
    })
    assert reg.status_code == 200
    token = reg.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    create = client.post("/games/create", json={"map_name": "standard", "initial_phase": "Movement"}, headers=headers)
    assert create.status_code == 200
    game_id = create.json()["game_id"]

    client.post(
        f"/games/{game_id}/join",
        json={"game_id": int(game_id), "power": "FRANCE"},
        headers=headers,
    )
    fill_with_dummies(game_id)

    set_orders = client.post(
        "/games/set_orders",
        json={"game_id": game_id, "power": "FRANCE", "orders": ["A PAR - BUR"]},
        headers=headers,
    )
    assert set_orders.status_code == 200


class TestLinkingAFreshWebLoginToAPlayedTelegram:
    """Someone plays through the bot first (a Telegram-only account holding their seat),
    then registers on the web and links. The link proves they own both; it used to
    refuse with "already linked to another account", forever."""

    def _played_on_telegram(self, client):
        from tests.test_quit_and_replace import _game_with_france
        return _game_with_france(client)

    def _web_code(self, client, prefix="merge"):
        email = _unique_email(prefix)
        reg = client.post("/auth/register", json={"email": email, "password": "pass12345"})
        assert reg.status_code == 200, reg.text
        token = reg.json()["access_token"]
        code = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token}"}).json()["code"]
        return email, token, reg.json()["user"]["id"], code

    def test_the_telegram_account_takes_over_the_web_login(self, client):
        _skip_if_no_db()
        from server.api.shared import db_service

        game_id, tg = self._played_on_telegram(client)
        played = db_service.get_user_by_telegram_id(tg)
        email, old_token, web_id, code = self._web_code(client)

        resp = client.post("/auth/telegram/link", json={"telegram_id": tg, "code": code}, headers=_BOT)
        assert resp.status_code == 200, resp.text
        assert resp.json()["merged"] is True

        login = client.post("/auth/login", json={"email": email, "password": "pass12345"})
        assert login.status_code == 200, login.text
        me = client.get("/auth/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"}).json()
        assert (me["id"], me["telegram_id"], me["email"]) == (played.id, tg, email)
        # The seat came along, because nothing moved: the web login moved to it.
        seat = next(p for p in client.get(f"/games/{game_id}/players").json() if p["power"] == "FRANCE")
        assert seat["user_id"] == played.id
        # The empty web account is gone, and so is its session.
        assert db_service.get_user_by_id(web_id) is None
        assert client.get("/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code == 401

    def test_a_telegram_account_with_its_own_web_login_is_not_taken_over(self, client):
        _skip_if_no_db()
        first_email, _, _, first_code = self._web_code(client, "owner")
        tg = f"tg_owned_{int(time.time() * 1000)}"
        assert client.post("/auth/telegram/link", json={"telegram_id": tg, "code": first_code}, headers=_BOT).status_code == 200
        _, _, second_id, second_code = self._web_code(client, "intruder")

        resp = client.post("/auth/telegram/link", json={"telegram_id": tg, "code": second_code}, headers=_BOT)
        assert resp.status_code == 409
        assert resp.json()["detail"].startswith("This Telegram is already linked to another account that has its own web login")
        from server.api.shared import db_service
        assert db_service.get_user_by_telegram_id(tg).email == first_email
        assert db_service.get_user_by_id(second_id) is not None

    def test_a_web_account_that_already_plays_is_not_folded_in(self, client):
        _skip_if_no_db()
        from server.api.shared import db_service

        _, tg = self._played_on_telegram(client)
        email, token, web_id, _ = self._web_code(client, "busy")
        other_game = client.post("/games/create", json={"map_name": "standard"}, headers={"Authorization": f"Bearer {token}"}).json()["game_id"]
        joined = client.post(f"/games/{other_game}/join", json={"power": "ENGLAND"}, headers={"Authorization": f"Bearer {token}"})
        assert joined.status_code == 200 and joined.json()["status"] == "ok", joined.text
        code = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token}"}).json()["code"]

        resp = client.post("/auth/telegram/link", json={"telegram_id": tg, "code": code}, headers=_BOT)
        assert resp.status_code == 409
        assert db_service.get_user_by_id(web_id).email == email
        assert db_service.get_user_by_telegram_id(tg).email is None


def test_link_code_response_names_the_bot(client):
    """POST /auth/me/link_code returns bot_username so the web page can link t.me/<bot>."""
    _skip_if_no_db()
    from server.api.shared import BOT_USERNAME
    reg = client.post("/auth/register", json={"email": _unique_email("link_bot"), "password": "pass12345"})
    token = reg.json()["access_token"]
    resp = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["bot_username"] == BOT_USERNAME
    assert BOT_USERNAME


class TestTelegramLinkNeedsTheBotSecret:
    """Only the bot can vouch that a ``telegram_id`` is the one sending ``/link``.
    Without the secret, a web user could bind their own code to anyone's Telegram."""

    def _code(self, client, prefix):
        email = _unique_email(prefix)
        reg = client.post("/auth/register", json={"email": email, "password": "pass12345"})
        assert reg.status_code == 200, reg.text
        token = reg.json()["access_token"]
        code = client.post("/auth/me/link_code", headers={"Authorization": f"Bearer {token}"}).json()["code"]
        return email, token, reg.json()["user"]["id"], code

    @pytest.mark.parametrize("headers", [{}, {"X-Bot-Secret": "wrong"}])
    def test_a_bot_only_account_is_not_taken_over(self, client, headers):
        _skip_if_no_db()
        from server.api.shared import db_service
        from tests.test_quit_and_replace import _game_with_france

        _, victim_tg = _game_with_france(client)
        victim = db_service.get_user_by_telegram_id(victim_tg)
        email, token, attacker_id, code = self._code(client, "takeover")

        resp = client.post("/auth/telegram/link", json={"telegram_id": victim_tg, "code": code}, headers=headers)

        assert resp.status_code == 401
        assert resp.json()["detail"] == "Not authenticated: this endpoint requires the 'X-Bot-Secret' header."
        assert db_service.get_user_by_telegram_id(victim_tg).id == victim.id
        assert db_service.get_user_by_telegram_id(victim_tg).email is None
        assert db_service.get_user_by_id(attacker_id).email == email
        me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.json()["telegram_linked"] is False
        # The code was not consumed: the real bot can still use it.
        ok = client.post("/auth/telegram/link", json={"telegram_id": f"tg_own_{attacker_id}", "code": code}, headers=_BOT)
        assert ok.status_code == 200, ok.text

    def test_an_unregistered_telegram_id_is_not_pre_claimed(self, client):
        _skip_if_no_db()
        from server.api.shared import db_service

        _, token, _, code = self._code(client, "preclaim")
        tg = f"tg_preclaim_{int(time.time() * 1000)}"

        resp = client.post("/auth/telegram/link", json={"telegram_id": tg, "code": code})

        assert resp.status_code == 401
        assert db_service.get_user_by_telegram_id(tg) is None
        me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.json()["telegram_linked"] is False
