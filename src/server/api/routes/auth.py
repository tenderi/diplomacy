"""
Auth routes: register, login, refresh, me, link_code, link_telegram.

Uses JWT (PyJWT) for access/refresh tokens and bcrypt for passwords.
Password reset emails can be sent via SMTP when DIPLOMACY_SMTP_* env vars are set.
"""
import logging
import os
import re
import smtplib
import time
from email.mime.text import MIMEText
from email.utils import formataddr
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, field_validator
from sqlalchemy.exc import IntegrityError

from server.nickname import normalize_nickname

from ..shared import BOT_USERNAME, db_service, invalidate_user_caches, is_bot_secret, notify_user

# Password hashing: use bcrypt directly (avoids passlib/bcrypt version quirks)
try:
    import bcrypt
    _bcrypt_available = True
except ImportError:  # pragma: no cover
    _bcrypt_available = False

router = APIRouter(prefix="/auth", tags=["auth"])

_startup_logger = logging.getLogger(__name__)

# JWT config from env (min 32 bytes for HS256 per RFC 7518)
_JWT_SECRET_DEFAULT = "dev-secret-change-in-production-32b"
JWT_SECRET = os.environ.get("DIPLOMACY_JWT_SECRET", _JWT_SECRET_DEFAULT)
if JWT_SECRET == _JWT_SECRET_DEFAULT:
    _startup_logger.error(
        "SECURITY: DIPLOMACY_JWT_SECRET is set to the default dev value. "
        "Set it before deploying to production."
    )
    if os.environ.get("DIPLOMACY_ENVIRONMENT") == "production":
        raise RuntimeError(
            "DIPLOMACY_JWT_SECRET must be set to a strong secret in production. "
            "Refusing to start with the default value."
        )

JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30
REFRESH_TOKEN_EXPIRE_DAYS = 7
#: A refresh chain ends this long after the password login that started it.
SESSION_MAX_AGE_DAYS = 30

# Optional Bearer (for routes that support both Bearer and body telegram_id)
http_bearer = HTTPBearer(auto_error=False)

# --- Generic in-process rate limiting ---
#
# One shared mechanism for every password-auth-adjacent endpoint below
# (/auth/login, /auth/token, /auth/register, /auth/telegram/link) instead of a
# bespoke limiter per route. Each bucket is keyed by a namespaced string (e.g.
# "login_email:a@b.com", "login_ip:1.2.3.4", "register_ip:1.2.3.4",
# "link_ip:1.2.3.4") holding the Unix timestamps of recent *counted* attempts.
# This is in-process state: fine for the current single-worker deployment
# (see CLAUDE.md's infra section), but would need a shared store (e.g. Redis)
# behind multiple uvicorn workers.
#
# This is a *plain* dict, not a defaultdict: an attacker who hammers
# /auth/login with random, never-repeated email addresses must not be able to
# grow this dict without bound just by having each key *checked*. Only
# _record_attempt (a real, counted attempt) may create a key, and any bucket
# that purges down to empty is deleted immediately rather than left behind as
# an empty list -- otherwise a key that is checked exactly once (e.g. a
# one-off unknown-email guess) would live forever.
_rate_limit_attempts: Dict[str, List[float]] = {}


def reset_rate_limits() -> None:
    """Test helper: clear every rate-limit bucket.

    The limiter is module-level state that otherwise accumulates across the
    whole pytest session and starts 429ing tests that legitimately
    register/log in repeatedly. Call this from an autouse fixture between
    tests (see tests/conftest.py) rather than tuning thresholds up until
    tests happen to pass.
    """
    _rate_limit_attempts.clear()


def _check_rate_limit(
    key: str, max_attempts: int, window_seconds: int, detail: str = "Too many attempts. Please try again later."
) -> None:
    """Raise HTTP 429 with a Retry-After header if `key` already has
    max_attempts counted attempts within the trailing window_seconds.

    Purges expired attempts as a side effect and deletes the bucket entirely
    if that empties it, so checking a key that turns out to have no (or only
    expired) attempts never leaves a permanent dict entry behind. Does not
    record anything by itself -- callers decide what counts as an attempt and
    call _record_attempt explicitly (e.g. only failed logins, not successful
    ones).
    """
    now = time.time()
    window_start = now - window_seconds
    bucket = _rate_limit_attempts.get(key)
    if bucket is None:
        return
    while bucket and bucket[0] <= window_start:
        bucket.pop(0)
    if not bucket:
        del _rate_limit_attempts[key]
        return
    if len(bucket) >= max_attempts:
        retry_after = max(1, int(bucket[0] + window_seconds - now) + 1)
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={"Retry-After": str(retry_after)},
        )


def _record_attempt(key: str) -> None:
    _rate_limit_attempts.setdefault(key, []).append(time.time())


# /auth/login and /auth/token share these buckets and thresholds: they are the
# same password-guessing surface (JSON body vs. OAuth2 form), so an attacker
# switching endpoints must not get a fresh budget. Per-email stops a
# distributed attack against one account from many IPs; the coarser per-IP
# ceiling stops one host credential-stuffing many accounts.
_LOGIN_EMAIL_RATE_LIMIT_MAX = 5
_LOGIN_EMAIL_RATE_LIMIT_WINDOW = 900  # 15 minutes
_LOGIN_IP_RATE_LIMIT_MAX = 20
_LOGIN_IP_RATE_LIMIT_WINDOW = 900  # 15 minutes

# /auth/register: account-creation spam, not credential guessing -- there's no
# existing account to key on, so per-IP only. Coarser than the login limits
# since legitimately registering a few accounts in a row from one IP is
# normal (a household signing up multiple players, or a test suite).
_REGISTER_IP_RATE_LIMIT_MAX = 20
_REGISTER_IP_RATE_LIMIT_WINDOW = 3600  # 1 hour

# /auth/forgot_password: every request can send a message (email or Telegram)
# to someone, so it is limited even though it never reveals whether the
# account exists. Per IP: 429 like the others. Per email: silently sends
# nothing more (a 429 would tell the caller the address has an account).
_FORGOT_IP_RATE_LIMIT_MAX = 10
_FORGOT_IP_RATE_LIMIT_WINDOW = 3600  # 1 hour
_FORGOT_EMAIL_RATE_LIMIT_MAX = 3
_FORGOT_EMAIL_RATE_LIMIT_WINDOW = 3600  # 1 hour

# /auth/telegram/link (pre-existing; now expressed via the shared helpers above).
_LINK_RATE_LIMIT_MAX = 5
_LINK_RATE_LIMIT_WINDOW = 600  # 10 minutes


# --- Request/Response models ---
class RegisterRequest(BaseModel):
    email: str
    password: str
    nickname: Optional[str] = None

    @field_validator("nickname")
    @classmethod
    def nickname_rules(cls, v: Optional[str]) -> Optional[str]:
        return normalize_nickname(v)

    @field_validator("email")
    @classmethod
    def email_lower(cls, v: str) -> str:
        return v.strip().lower() if v else v

    @field_validator("password")
    @classmethod
    def password_min_length(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        return v


class LoginRequest(BaseModel):
    email: str
    password: str

    @field_validator("email")
    @classmethod
    def email_lower(cls, v: str) -> str:
        return v.strip().lower() if v else v


class RefreshRequest(BaseModel):
    refresh_token: str


class LinkTelegramRequest(BaseModel):
    telegram_id: str
    code: str


class ForgotPasswordRequest(BaseModel):
    email: str

    @field_validator("email")
    @classmethod
    def email_lower(cls, v: str) -> str:
        return v.strip().lower() if v else v


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def password_min_length(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        return v


# --- Helpers ---
# bcrypt reads only the first 72 bytes of a password. bcrypt 5 raises ValueError
# on a longer one instead of truncating it, so hashing and checking must both
# truncate, the same way, or a long password could never log in.
_BCRYPT_MAX_BYTES = 72


def _password_bytes(password: str) -> bytes:
    return password.encode("utf-8")[:_BCRYPT_MAX_BYTES]


def _hash_password(password: str) -> str:
    if not _bcrypt_available:
        raise HTTPException(status_code=500, detail="Password hashing not available (install bcrypt)")
    hashed = bcrypt.hashpw(_password_bytes(password), bcrypt.gensalt())
    return hashed.decode("ascii")


def _verify_password(plain: str, hashed: str) -> bool:
    if not _bcrypt_available:
        return False
    try:
        return bcrypt.checkpw(_password_bytes(plain), hashed.encode("ascii"))
    except ValueError:  # bcrypt rejects a malformed stored hash
        return False


# A precomputed bcrypt hash of an unguessable constant. /auth/login and
# /auth/token always run a bcrypt comparison against *some* hash -- this one
# when the email doesn't exist -- rather than returning 401 immediately for
# an unknown email. Without it, "unknown email" would be measurably faster
# than "wrong password" (a timing side-channel) and would skip the
# rate-limit recording below entirely, giving an attacker a free, unlimited
# way to enumerate valid emails.
_DUMMY_PASSWORD_HASH: Optional[str] = (
    bcrypt.hashpw(b"dummy-password-for-constant-time-auth-checks", bcrypt.gensalt()).decode("ascii")
    if _bcrypt_available
    else None
)


def _create_access_token(user_id: int, token_version: int = 0) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    payload = {"sub": str(user_id), "exp": expire, "type": "access", "tv": token_version}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _create_refresh_token(user_id: int, token_version: int = 0, auth_time: Optional[int] = None) -> str:
    """``auth_time`` is the epoch second of the password login that started the
    session; every refresh carries it forward, so the chain ends SESSION_MAX_AGE_DAYS
    after that login however often it is refreshed."""
    now = datetime.now(timezone.utc)
    expire = now + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    payload = {
        "sub": str(user_id),
        "exp": expire,
        "type": "refresh",
        "tv": token_version,
        "auth_time": int(now.timestamp()) if auth_time is None else auth_time,
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _issue_tokens(user: Any, auth_time: Optional[int] = None) -> Dict[str, str]:
    """A fresh access/refresh pair for ``user`` at its current token_version."""
    version = int(getattr(user, "token_version", 0) or 0)
    return {
        "access_token": _create_access_token(user.id, version),
        "refresh_token": _create_refresh_token(user.id, version, auth_time),
        "token_type": "bearer",
    }


def _decode_token(token: str, expected_type: str) -> Optional[Dict[str, Any]]:
    """The token's claims if it is a valid, unexpired token of ``expected_type``."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("type") != expected_type:
            return None
        payload["sub"] = int(payload["sub"])
        payload["tv"] = int(payload.get("tv", 0))
        return payload
    except (jwt.InvalidTokenError, ValueError, KeyError, TypeError):
        return None


class _BadToken(Exception):
    """The token does not decode, has expired, or has been revoked."""


def _token_user(token: str, expected_type: str) -> Optional[Any]:
    """The user row a token names: None if the account is gone, and possibly
    inactive (callers check ``is_active``). Raises ``_BadToken`` for a token that
    does not decode or has been revoked."""
    payload = _decode_token(token, expected_type)
    if payload is None:
        raise _BadToken()
    return _payload_user(payload)


def _payload_user(payload: Dict[str, Any]) -> Optional[Any]:
    """The user decoded claims name (see ``_token_user``).

    Raises ``_BadToken`` when the token's ``tv`` claim no longer matches the
    user's ``token_version`` (EU-M1): bumping the version (password reset, log
    out everywhere, deactivation) revokes every token issued before. A token
    issued before the claim existed counts as version 0, so it keeps working
    until the first bump. An inactive user's token is returned as is, so it is
    refused as inactive rather than as revoked.
    """
    user = db_service.get_user_by_id(payload["sub"])
    if user is None or not getattr(user, "is_active", True):
        return user
    if payload["tv"] != int(getattr(user, "token_version", 0) or 0):
        raise _BadToken()
    return user


# --- Dependencies ---
def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
) -> Any:
    """Require valid Bearer access token; return user model or raise 401."""
    if not credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    try:
        user = _token_user(credentials.credentials, "access")
    except _BadToken:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token") from None
    if not user or not getattr(user, "is_active", True):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    return user


def get_current_user_optional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
) -> Optional[Any]:
    """If Bearer token present and valid, return user; else return None. Used with telegram_id fallback."""
    if not credentials:
        return None
    try:
        user = _token_user(credentials.credentials, "access")
    except _BadToken:
        return None
    if user is None or not getattr(user, "is_active", True):
        return None
    return user


def resolve_user_or_telegram(
    credentials: Optional[HTTPAuthorizationCredentials],
    telegram_id: Optional[str],
    bot_secret: Optional[str] = None,
) -> Any:
    """Resolve to user from Bearer token or from telegram_id+bot_secret.

    ``bot_secret`` is the ``X-Bot-Secret`` header: the only place the bot
    sends it (a request body's ``bot_secret`` is ignored).

    The telegram_id fallback requires a valid BOT_SECRET to prevent impersonation.
    Raises 401 if neither Bearer token nor authenticated telegram_id resolves to a user.
    """
    user = None
    if credentials:
        try:
            user = _token_user(credentials.credentials, "access")
        except _BadToken:
            user = None
    if user is None and telegram_id:
        if not is_bot_secret(bot_secret):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated: bot_secret required for telegram_id auth",
            )
        user = db_service.get_user_by_telegram_id(telegram_id)
        if user is None:
            # The bot is vouched for, so this is a player who never registered:
            # say what to do (the bot shows ``detail`` verbatim). Still a 401.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="You're not registered yet: send /start to the bot first.",
            )
    if user is None or not getattr(user, "is_active", True):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return user


def require_bot_secret(x_bot_secret: Optional[str] = Header(None)) -> None:
    """Dependency: the caller must present ``X-Bot-Secret`` matching ``DIPLOMACY_BOT_SECRET``.

    Stricter than ``require_bot_or_user``: a logged-in browser user is *not*
    enough. Used by ``/bot/outbox``, which hands out other players' pending
    DMs and lets the caller mark them delivered -- only the bot has any
    business there. With no secret configured the endpoints are simply closed
    (401), never open.
    """
    if is_bot_secret(x_bot_secret):
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated: this endpoint requires the 'X-Bot-Secret' header.",
    )


def require_bot_or_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> None:
    """Dependency: require either a valid JWT Bearer token or a matching X-Bot-Secret header.

    Used on endpoints called by both the browser frontend (Bearer) and the Telegram bot (X-Bot-Secret).

    The 401 names both accepted credentials (G6). It previously said only
    "Not authenticated", which is what made `/games/create` feel like a wart --
    seeding a game by hand looked like the endpoint was broken rather than like a
    missing header. The auth requirement itself is deliberate and stays; see that
    route's docstring.

    A decoded token is not enough on its own: the user it names must still exist
    and be active (BH4), as in ``get_current_user``. Otherwise a deactivated or
    deleted account's unexpired access token would keep working on every route
    guarded only by this dependency. The user lookup runs only for a token that
    decodes; the bot-secret path does not touch the database.
    """
    token_user_inactive = False
    if credentials:
        try:
            user = _token_user(credentials.credentials, "access")
        except _BadToken:
            pass
        else:
            if user and getattr(user, "is_active", True):
                return
            token_user_inactive = True
    if is_bot_secret(x_bot_secret):
        return
    if token_user_inactive:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=(
            "Not authenticated. This endpoint needs either an 'Authorization: Bearer "
            "<access_token>' header (register or log in via /auth/register or /auth/login) "
            "or an 'X-Bot-Secret' header matching DIPLOMACY_BOT_SECRET."
        ),
    )


def require_bot_or_game_member(
    game_id: str,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> None:
    """Dependency: the bot secret, or a signed-in user seated in or creator of ``game_id``.

    For per-game writes that ``require_bot_or_user`` alone leaves open to every
    account (CC1: ``POST .../snapshot`` and ``.../generate_map``). An unknown game
    is 404 for a signed-in caller, so it does not depend on membership; the bot
    passes through and gets the route's own 404.
    """
    require_bot_or_user(credentials, x_bot_secret)  # the 401s, with their messages
    if is_bot_secret(x_bot_secret):
        return
    user = resolve_user_or_telegram(credentials, None)
    game = db_service.get_game_by_game_id(game_id)
    if game is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Game not found")
    if game.created_by_user_id is not None and int(game.created_by_user_id) == int(user.id):
        return
    if db_service.get_player_by_game_id_and_user_id(game_id=int(game.id), user_id=int(user.id)) is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You are not a player in this game.")


def require_game_reader(
    game_id: str,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> None:
    """Dependency on every game *read* route: may this caller see ``game_id``? (EU-M3)

    An open game is public. A restricted one (linked to a Telegram group, or
    with a join password) is readable only with the bot secret -- the bot
    decides which Telegram users see what -- or by a signed-in member
    (``DatabaseService.game_read_access``). Anyone else gets the same 404 as
    for a game that does not exist, so walking the sequential ids does not
    even reveal which restricted games exist. An unknown game passes through
    to the route's own 404.

    A dependency, not a body check: on a ``@cached_response`` route the body
    runs only on a cache miss, and the cached answer (the same for every
    reader) must never reach a caller this refuses.
    """
    if is_bot_secret(x_bot_secret):
        return
    user = get_current_user_optional(credentials)
    allowed = db_service.game_read_access(game_id, int(user.id) if user is not None else None)
    if allowed is False:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Game not found")


def _user_response(user: Any) -> Dict[str, Any]:
    return {
        "id": user.id,
        "email": getattr(user, "email", None),
        "nickname": getattr(user, "nickname", None),
        "telegram_id": getattr(user, "telegram_id", None),
        "telegram_linked": getattr(user, "telegram_id", None) is not None and str(user.telegram_id).strip() != "",
    }


# --- Routes ---
@router.post("/register")
def register(req: RegisterRequest, request: Request) -> Dict[str, Any]:
    """Register with email and password. Returns user and tokens."""
    client_ip = request.client.host if request.client else "unknown"
    # Coarser, IP-only: every call counts (not just failures) -- this guards
    # account-creation spam/volume, not credential guessing.
    _check_rate_limit(
        f"register_ip:{client_ip}", _REGISTER_IP_RATE_LIMIT_MAX, _REGISTER_IP_RATE_LIMIT_WINDOW
    )
    _record_attempt(f"register_ip:{client_ip}")
    if not _bcrypt_available:
        raise HTTPException(status_code=500, detail="Auth not configured (bcrypt)")
    email = req.email.strip().lower()
    if not re.match(r"^[^@]+@[^@]+\.[^@]+$", email):
        raise HTTPException(status_code=400, detail="Invalid email format")
    existing = db_service.get_user_by_email(email)
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    if req.nickname and db_service.nickname_taken(req.nickname):
        raise HTTPException(status_code=409, detail="That nickname is taken")
    password_hash = _hash_password(req.password)
    try:
        user = db_service.create_user_with_password(
            email=email,
            password_hash=password_hash,
            nickname=req.nickname,
        )
    except IntegrityError as e:  # taken between the check and the write: say which
        constraint = str(getattr(getattr(e.orig, "diag", None), "constraint_name", "") or "")
        if "nickname" not in constraint and db_service.get_user_by_email(email):
            raise HTTPException(status_code=409, detail="Email already registered") from e
        raise HTTPException(status_code=409, detail="That nickname is taken") from e
    return {"user": _user_response(user), **_issue_tokens(user)}


@router.post("/login")
def login(req: LoginRequest, request: Request) -> Dict[str, Any]:
    """Login with email and password. Returns user and tokens."""
    client_ip = request.client.host if request.client else "unknown"
    email = req.email  # already lowercased/stripped by the model validator
    _check_rate_limit(f"login_ip:{client_ip}", _LOGIN_IP_RATE_LIMIT_MAX, _LOGIN_IP_RATE_LIMIT_WINDOW)
    _check_rate_limit(
        f"login_email:{email}", _LOGIN_EMAIL_RATE_LIMIT_MAX, _LOGIN_EMAIL_RATE_LIMIT_WINDOW
    )
    user = db_service.get_user_by_email(email)
    # Always run the bcrypt comparison, even for an unknown email (against
    # _DUMMY_PASSWORD_HASH) -- no early return -- so "no such user" and
    # "wrong password" take the same time and land in the same branch below.
    password_hash = getattr(user, "password_hash", None) if user else None
    password_ok = _verify_password(req.password, password_hash or _DUMMY_PASSWORD_HASH or "")
    if not user or not password_hash or not password_ok:
        # Only failed attempts burn the budget: a legitimate user logging in
        # repeatedly (as the test suite does) never reaches this branch, so
        # normal use can't trip the limiter.
        _record_attempt(f"login_ip:{client_ip}")
        _record_attempt(f"login_email:{email}")
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not getattr(user, "is_active", True):
        raise HTTPException(status_code=401, detail="Account inactive")
    return {"user": _user_response(user), **_issue_tokens(user)}


@router.post("/token")
def token(request: Request, form: OAuth2PasswordRequestForm = Depends()) -> Dict[str, Any]:
    """OAuth2 compatible token endpoint (username=email, password). For Swagger Authorize."""
    client_ip = request.client.host if request.client else "unknown"
    email = form.username.strip().lower()
    # Shares buckets with /auth/login -- same credential-guessing surface, so
    # an attacker can't dodge the limiter by switching endpoints.
    _check_rate_limit(f"login_ip:{client_ip}", _LOGIN_IP_RATE_LIMIT_MAX, _LOGIN_IP_RATE_LIMIT_WINDOW)
    _check_rate_limit(
        f"login_email:{email}", _LOGIN_EMAIL_RATE_LIMIT_MAX, _LOGIN_EMAIL_RATE_LIMIT_WINDOW
    )
    user = db_service.get_user_by_email(form.username)
    password_hash = getattr(user, "password_hash", None) if user else None
    password_ok = _verify_password(form.password, password_hash or _DUMMY_PASSWORD_HASH or "")
    if not user or not password_hash or not password_ok:
        _record_attempt(f"login_ip:{client_ip}")
        _record_attempt(f"login_email:{email}")
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not getattr(user, "is_active", True):
        raise HTTPException(status_code=401, detail="Account inactive")
    return _issue_tokens(user)


@router.post("/refresh")
def refresh(req: RefreshRequest) -> Dict[str, Any]:
    """Exchange refresh token for new access (and refresh) token."""
    payload = _decode_token(req.refresh_token, "refresh")
    try:
        if payload is None:
            raise _BadToken()
        user = _payload_user(payload)
    except _BadToken:
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token") from None
    if not user or not getattr(user, "is_active", True):
        raise HTTPException(status_code=401, detail="User not found or inactive")
    # A refresh token from before the auth_time claim starts its session clock now.
    auth_time = payload.get("auth_time")
    if not isinstance(auth_time, int):
        auth_time = int(datetime.now(timezone.utc).timestamp())
    if datetime.now(timezone.utc).timestamp() - auth_time > SESSION_MAX_AGE_DAYS * 86400:
        raise HTTPException(status_code=401, detail="Session expired: log in again")
    return _issue_tokens(user, auth_time)


@router.get("/me")
def me(current_user: Any = Depends(get_current_user)) -> Dict[str, Any]:
    """Return current user (requires Bearer token)."""
    return _user_response(current_user)


class NicknameRequest(BaseModel):
    #: ``None`` or blank clears it.
    nickname: Optional[str] = None

    @field_validator("nickname")
    @classmethod
    def nickname_rules(cls, v: Optional[str]) -> Optional[str]:
        return normalize_nickname(v)


def set_nickname_or_409(user_id: int, nickname: Optional[str]) -> None:
    """Set ``user_id``'s nickname, or 409 if another account has it (ignoring case)."""
    if nickname and db_service.nickname_taken(nickname, except_user_id=user_id):
        raise HTTPException(status_code=409, detail="That nickname is taken")
    try:
        db_service.set_nickname(user_id, nickname)
    except IntegrityError:  # taken between the check and the write
        raise HTTPException(status_code=409, detail="That nickname is taken")
    user = db_service.get_user_by_id(user_id)  # the cached seat list shows the nickname
    invalidate_user_caches(user_id, getattr(user, "telegram_id", None))


@router.patch("/me")
def update_me(req: NicknameRequest, current_user: Any = Depends(get_current_user)) -> Dict[str, Any]:
    """Set or clear the caller's nickname."""
    set_nickname_or_409(int(current_user.id), req.nickname)
    return _user_response(db_service.get_user_by_id(int(current_user.id)))


@router.post("/me/link_code")
def create_link_code(
    current_user: Any = Depends(get_current_user),
) -> Dict[str, Any]:
    """Create a one-time code to link Telegram to this account. Code valid for 10 minutes.
    Uses 8 URL-safe alphanumeric characters (~48 bits of entropy)."""
    ttl_minutes = 10
    code, expires_at = db_service.create_link_code(current_user.id, ttl_minutes=ttl_minutes)
    return {
        "code": code,
        "expires_in_seconds": ttl_minutes * 60,
        # The bot to send /link <code> to (the page links t.me/<it>).
        "bot_username": BOT_USERNAME,
        "expires_at": expires_at.replace(tzinfo=timezone.utc).isoformat(),  # stored naive UTC
    }


@router.post("/me/unlink_telegram")
def unlink_telegram(current_user: Any = Depends(get_current_user)) -> Dict[str, Any]:
    """Unlink Telegram from the current account (requires Bearer token)."""
    if not getattr(current_user, "telegram_id", None):
        return {"status": "ok", "message": "No Telegram linked."}
    db_service.unlink_telegram(current_user.id)
    invalidate_user_caches(int(current_user.id), current_user.telegram_id)
    return {"status": "ok", "message": "Telegram unlinked."}


@router.post("/logout_all")
def logout_all(current_user: Any = Depends(get_current_user)) -> Dict[str, Any]:
    """Log out everywhere: revoke every access and refresh token issued to the
    current user, this one included (requires Bearer token)."""
    db_service.bump_token_version(int(current_user.id))
    return {"status": "ok", "message": "Logged out on every device."}


# Forgot password: TTL for reset token (minutes)
PASSWORD_RESET_TTL_MINUTES = 60

_logger = logging.getLogger("diplomacy.server.api.auth")

# SMTP env vars (optional): DIPLOMACY_SMTP_HOST, DIPLOMACY_SMTP_PORT, DIPLOMACY_SMTP_USER,
# DIPLOMACY_SMTP_PASSWORD, DIPLOMACY_SMTP_FROM, DIPLOMACY_SMTP_USE_TLS


def _send_password_reset_link(email: str, reset_link: str, telegram_id: Optional[str] = None) -> None:
    """Deliver a reset link. **Telegram first**: an account linked to Telegram
    gets it from the bot (the durable outbox) and nothing else. Email is the
    fallback -- for an account with no linked Telegram, or if the message
    could not be queued -- and needs SMTP (DIPLOMACY_SMTP_HOST). With neither,
    the link is only logged (and only with DIPLOMACY_DEV_SHOW_RESET_LINK set)."""
    delivered = False
    if telegram_id:
        delivered = notify_user(
            telegram_id,
            "Someone asked to reset the password of your Diplomacy website account "
            f"({email}). If it was you, open this link within an hour to choose a new one:\n\n"
            f"{reset_link}\n\n"
            "If it wasn't you, ignore this message: your password has not changed.",
        ) is not None
        if delivered:
            _logger.info("Password reset link for %s sent via Telegram", email)
    smtp_host = os.environ.get("DIPLOMACY_SMTP_HOST", "").strip()
    if not delivered and smtp_host:
        try:
            _send_password_reset_email_smtp(email, reset_link, smtp_host)
            _logger.info("Password reset email sent to %s via SMTP", email)
            delivered = True
        except (smtplib.SMTPException, OSError) as e:
            _logger.warning("Failed to send password reset email to %s: %s", email, e)
    if os.environ.get("DIPLOMACY_DEV_SHOW_RESET_LINK"):
        _logger.info("Password reset link for %s: %s", email, reset_link)
    elif not delivered:
        _logger.warning(
            "Password reset requested for %s but nothing could deliver it: no linked "
            "Telegram account and no working SMTP (DIPLOMACY_SMTP_HOST)",
            email,
        )


def _send_password_reset_email_smtp(recipient: str, reset_link: str, host: str) -> None:
    """Send a single password-reset email via SMTP. Raises on failure."""
    port = int(os.environ.get("DIPLOMACY_SMTP_PORT", "587"))
    use_tls = os.environ.get("DIPLOMACY_SMTP_USE_TLS", "1").strip().lower() in ("1", "true", "yes")
    user = os.environ.get("DIPLOMACY_SMTP_USER", "").strip()
    password = os.environ.get("DIPLOMACY_SMTP_PASSWORD", "").strip()
    from_addr = os.environ.get("DIPLOMACY_SMTP_FROM", user or "noreply@diplomacy").strip()
    from_name = os.environ.get("DIPLOMACY_SMTP_FROM_NAME", "Diplomacy").strip()

    subject = "Password reset - Diplomacy"
    body = f"""You requested a password reset. Use this link to set a new password (valid for 1 hour):\n\n{reset_link}\n\nIf you did not request this, you can ignore this email."""
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr((from_name, from_addr))
    msg["To"] = recipient

    with smtplib.SMTP(host, port, timeout=30) as smtp:
        if use_tls:
            smtp.starttls()
        if user and password:
            smtp.login(user, password)
        smtp.sendmail(from_addr, [recipient], msg.as_string())


@router.post("/forgot_password")
def forgot_password(req: ForgotPasswordRequest, request: Request) -> Dict[str, Any]:
    """Request a password reset. Always returns 200 to avoid email enumeration.

    The link goes to the account's linked Telegram if it has one, and by email
    (DIPLOMACY_SMTP_HOST) only otherwise (``_send_password_reset_link``).
    Rate-limited per IP (429) and per email (silently). Set
    DIPLOMACY_PASSWORD_RESET_BASE_URL for the link URL;
    DIPLOMACY_DEV_SHOW_RESET_LINK=1 returns the link in the response for dev."""
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(f"forgot_ip:{client_ip}", _FORGOT_IP_RATE_LIMIT_MAX, _FORGOT_IP_RATE_LIMIT_WINDOW)
    _record_attempt(f"forgot_ip:{client_ip}")
    email = req.email.strip().lower()
    out: Dict[str, Any] = {
        "message": "If an account exists with this email, a reset link has been sent: "
        "as a Telegram message if the account is linked to Telegram, otherwise by email."
    }
    if not re.match(r"^[^@]+@[^@]+\.[^@]+$", email):
        return out
    try:
        _check_rate_limit(f"forgot_email:{email}", _FORGOT_EMAIL_RATE_LIMIT_MAX, _FORGOT_EMAIL_RATE_LIMIT_WINDOW)
    except HTTPException:
        _logger.info("Password reset for %s not sent again: per-address limit reached", email)
        return out
    _record_attempt(f"forgot_email:{email}")
    user = db_service.get_user_by_email(email)
    if user and getattr(user, "password_hash", None):
        token = db_service.create_password_reset_token(user.id, ttl_minutes=PASSWORD_RESET_TTL_MINUTES)
        base_url = os.environ.get("DIPLOMACY_PASSWORD_RESET_BASE_URL", "").rstrip("/")
        if base_url:
            reset_link = f"{base_url}/reset-password?token={token}"
            _send_password_reset_link(email, reset_link, getattr(user, "telegram_id", None))
            if os.environ.get("DIPLOMACY_DEV_SHOW_RESET_LINK"):
                out["reset_link"] = reset_link  # For dev/frontend to show link when email not configured
    return out


@router.post("/reset_password")
def reset_password(req: ResetPasswordRequest) -> Dict[str, Any]:
    """Set new password using a reset token (from forgot_password flow). Token is single-use and expires after PASSWORD_RESET_TTL_MINUTES (default 60)."""
    if not _bcrypt_available:
        raise HTTPException(status_code=500, detail="Password reset not available (install bcrypt)")
    user_id = db_service.consume_password_reset_token(req.token)
    if user_id is None:
        raise HTTPException(status_code=400, detail="Invalid or expired reset link")
    password_hash = _hash_password(req.new_password)
    db_service.set_user_password(user_id, password_hash)
    # The usual reason to reset is that someone else got in: end every session.
    db_service.bump_token_version(user_id)
    return {"message": "Password has been reset. You can now log in."}


def _check_link_rate_limit(telegram_id: str) -> None:
    """Raise 429 if this Telegram user made too many link attempts in the window.

    Keyed on the Telegram user alone: the endpoint is bot-only, so the client IP is
    always the bot's and an IP bucket would be shared by every user.
    """
    key = f"link_tid:{telegram_id}"
    _check_rate_limit(key, _LINK_RATE_LIMIT_MAX, _LINK_RATE_LIMIT_WINDOW)
    _record_attempt(key)  # counted regardless of outcome


@router.post("/telegram/link")
def link_telegram(
    req: LinkTelegramRequest, _: None = Depends(require_bot_secret)
) -> Dict[str, Any]:
    """Link Telegram to an account using a code: the bot's ``/link <code>``. **Bot secret only.**

    The body's ``telegram_id`` is trusted as the account the code is sent from,
    and only the bot can vouch for that. Without ``require_bot_secret`` a web
    user could mint a code for their own account and bind it to anyone's
    ``telegram_id`` (taking over a bot-only account through the merge below).
    """
    _check_link_rate_limit(req.telegram_id)
    user_id = db_service.consume_link_code(req.code)
    if user_id is None:
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    existing = db_service.get_user_by_telegram_id(req.telegram_id)
    if existing and existing.id != user_id:
        # Played on Telegram first, registered on the web later: the Telegram
        # account holds the games, so it takes over the web login.
        if db_service.merge_web_login_into_telegram_account(user_id, int(existing.id)):
            invalidate_user_caches(int(existing.id), req.telegram_id)  # may take the web nickname
            return {
                "status": "ok",
                "merged": True,
                "message": "Your web login now opens this Telegram account and its games. "
                "Log in again in the browser.",
            }
        raise HTTPException(
            status_code=409,
            detail="This Telegram is already linked to another account that has its own web login "
            "or games. Log in on the web with that account instead, or unlink Telegram from it first.",
        )
    if existing and existing.id == user_id:
        return {"status": "ok", "message": "Telegram already linked to your account."}
    old = db_service.get_user_by_id(user_id)
    db_service.set_user_telegram_id(user_id, req.telegram_id)
    invalidate_user_caches(user_id, req.telegram_id, getattr(old, "telegram_id", None))
    return {"status": "ok", "message": "Telegram linked to your account."}
