"""
Game management API routes.

This module contains all endpoints related to game creation, state management,
player management (join/quit/replace), deadlines, snapshots, and history.
"""
import secrets

from fastapi import APIRouter, HTTPException, Body, Depends, Header
from pydantic import BaseModel
from typing import Dict, List, Any, Optional
from datetime import datetime

from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from .admin import require_admin
from .auth import require_bot_or_game_member, require_game_reader, require_bot_or_user, resolve_user_or_telegram, get_current_user_optional, http_bearer
from .channels import link_or_409
from .auth import _check_rate_limit, _rate_limit_attempts, _hash_password, _record_attempt, _verify_password
from .orders import _authorize_power
from .. import shared as api_shared
from ..shared import (
    db_service, game_service, logger, scheduler_logger, is_admin_token, is_bot_secret,
    notify_players, notify_user, get_process_turn_lock, game_buttons,
    GroupPost, post_to_game_group, is_anonymous, player_rows, power_label, resolve_turn,
)
from ...deadline_schedule import ScheduleError, parse_schedule
from engine.types import GameStatus
from ...legal_orders import legal_orders_for_power
from ...response_cache import cached_response, invalidate_cache
from persistence.database import utcnow_naive
from persistence.database_service import DummySeatError, SeatHeldError
from persistence.game_repo import StaleGameError
from server.game_service import DEMO_MAP_NAME, GameOverError, OrderError
from server.nickname import display_name

router = APIRouter()

# --- Request Models ---
class CreateGameRequest(BaseModel):
    """Request model for creating a new game."""
    map_name: str = "standard"
    initial_phase: Optional[str] = None  # None or "Pregame" = lobby; "Movement" = start immediately (e.g. tests)
    # Stored for later use by POST .../deadline (a caller may arm a deadline
    # from it explicitly); does not itself arm a deadline at creation -- Track N
    # decided deadlines exist only when set explicitly.
    phase_length_seconds: Optional[int] = None
    # A weekly deadline schedule, e.g. "Mon,Wed,Fri 16:00" in ``deadline_timezone``
    # (see ``server.deadline_schedule``). Arms the first deadline once the game fills.
    deadline_schedule: Optional[str] = None
    deadline_timezone: str = "UTC"
    # Powers to leave to civil disorder from the start (W9): nobody may join
    # them and nobody waits on them. At most six -- one seat stays human.
    dummy_powers: List[str] = []
    # W10: process each turn as soon as all orders are in (and nobody waits).
    auto_process: bool = False
    # W8: make the game private -- /join then needs this password (the creator is exempt).
    join_password: Optional[str] = None
    # Anonymous: players are known only by their power -- announcements and
    # relayed messages name the power alone, and no API read says who holds a
    # seat. Public (the default): the player's nickname rides along with the power.
    # Fixed for the game's life.
    anonymous: bool = False
    # Random powers: a joining player does not choose -- the server seats them
    # in a random open power. Fixed for the game's life.
    random_powers: bool = False
    # The bot's way of saying who is creating the game (a browser caller is the
    # Bearer user); recorded as the game's creator.
    telegram_id: Optional[str] = None
    # Bot only: the Telegram group /newgame was typed in. The game is created
    # linked to it, or not at all (409) -- never left behind unlinked.
    channel_id: Optional[str] = None
    channel_name: Optional[str] = None
    # DV4c: the creator is seated in the new game as if they had joined it.
    # In a choose-your-power game this is their power (without it they are left
    # unseated, and the response says why); in a random-powers game it must be
    # left out, and they are dealt an open power.
    power: Optional[str] = None


class AutoProcessRequest(BaseModel):
    """Body for ``POST /games/{game_id}/auto_process`` (W10)."""
    enabled: bool
    telegram_id: Optional[str] = None


class WaitFlagRequest(BaseModel):
    """Body for ``POST /games/{game_id}/wait`` (W10)."""
    power: str
    waiting: bool = True
    telegram_id: Optional[str] = None


class SetDummyRequest(BaseModel):
    """Body for ``POST /games/{game_id}/dummies`` (W9)."""
    power: str
    dummy: bool = True
    telegram_id: Optional[str] = None

class AddPlayerRequest(BaseModel):
    """Request model for adding a player to a game."""
    game_id: str
    power: str

class SetDeadlineRequest(BaseModel):
    deadline: Optional[datetime] = None
    # Change the recurring phase length at the same time (seconds; 0 = none).
    # Omitted leaves it as it is. A bare phase-length change with no explicit
    # deadline arms one from the new length immediately.
    phase_length_seconds: Optional[int] = None
    # The bot sends the caller's id (vouched for by its X-Bot-Secret header) so the
    # route can check they are in the game and leave them out of the
    # "deadline set" fan-out (they get the reply). A browser caller is the
    # Bearer user.
    telegram_id: Optional[str] = None

class DeadlineScheduleRequest(BaseModel):
    """Body for ``POST /games/{game_id}/deadline/schedule``."""
    # "Mon,Wed,Fri 16:00", or "mon-fri 18:00; sun 12:00"; null removes the schedule.
    schedule: Optional[str] = None
    timezone: str = "UTC"  # IANA name the slot times are read in
    telegram_id: Optional[str] = None

class JoinGameRequest(BaseModel):
    """Body for ``POST /games/{game_id}/join``.

    ``game_id`` is **optional and redundant** -- the path is the single source of
    truth (G6). It used to be required, so omitting it was a 422 even though the
    value was right there in the URL, *and* supplying a different value than the
    path was accepted without complaint. Both are fixed: it may be omitted, and a
    value that disagrees with the path is a 400 rather than silently ignored.
    Kept in the model at all only because every existing caller sends it (the bot,
    the demo-game seeder, the web client, and ~40 tests); dropping the field
    outright would have made Pydantic reject them all.
    """
    telegram_id: Optional[str] = None  # Optional when using Bearer token (browser)
    game_id: Optional[int] = None  # redundant with the path; validated to agree if sent
    # Required, except in a random-powers game, where it must be left out: the
    # server picks the power and returns it in the response.
    power: Optional[str] = None
    join_password: Optional[str] = None  # W8: required for a private game

class QuitGameRequest(BaseModel):
    telegram_id: Optional[str] = None
    power: Optional[str] = None  # Optional: if provided, must match user's power

class ReplacePlayerRequest(BaseModel):
    telegram_id: Optional[str] = None
    power: str
    join_password: Optional[str] = None  # W8: required for a private game


class JoinPasswordRequest(BaseModel):
    """Body for ``POST /games/{game_id}/join_password`` (W8). Null opens the game."""
    join_password: Optional[str] = None
    telegram_id: Optional[str] = None


# W8: wrong-password guesses per user per game, as tight as the login limit.
_JOIN_PASSWORD_RATE_LIMIT_MAX = 5
_JOIN_PASSWORD_RATE_LIMIT_WINDOW = 900  # 15 minutes
# EU-L9: accounts are free, so also cap the failures on one game across all of them.
_JOIN_PASSWORD_GAME_LIMIT_MAX = 30
_JOIN_PASSWORD_GAME_LIMIT_WINDOW = 3600  # 1 hour
MIN_JOIN_PASSWORD_LENGTH = 8


def _checked_join_password(password: Optional[str]) -> Optional[str]:
    """The bcrypt hash for a new join password, or None to open the game."""
    if password is None:
        return None
    if not MIN_JOIN_PASSWORD_LENGTH <= len(password) <= 64:
        raise HTTPException(
            status_code=400,
            detail=f"A join password must be {MIN_JOIN_PASSWORD_LENGTH}-64 characters.",
        )
    return _hash_password(password)


def _require_group_join_via_bot(game_id: str, user: Any, bot_secret: Optional[str]) -> None:
    """A game that belongs to a Telegram group is joined through the bot, which
    first checks that the player is a member of that group (the server can't ask
    Telegram). A direct web join is refused -- it would sidestep that check --
    except for the game's creator."""
    row = db_service.get_game_by_game_id(str(game_id))
    if row is None or not row.channel_id or is_bot_secret(bot_secret):
        return
    if row.created_by_user_id is not None and int(row.created_by_user_id) == int(user.id):
        return
    raise HTTPException(
        status_code=403,
        detail="This game belongs to a Telegram group. Join it from the group, through the Diplomacy bot.",
    )


def _require_join_password(game_id: str, user: Any, supplied: Optional[str]) -> None:
    """Refuse (403) to seat ``user`` in a private game without its password (W8).

    Open games and the game's creator pass. Failed guesses count against a
    per-user, per-game budget (429 once it's spent), like login attempts.
    """
    password_hash = game_service.join_password_hash(game_id)
    if password_hash is None:
        return
    creator = (game_service.meta(game_id) or {}).get("created_by_user_id")
    if creator is not None and int(creator) == int(user.id):
        return
    key = f"join_pw:{game_id}:{user.id}"
    game_key = f"join_pw_game:{game_id}"
    _check_rate_limit(game_key, _JOIN_PASSWORD_GAME_LIMIT_MAX, _JOIN_PASSWORD_GAME_LIMIT_WINDOW)
    _check_rate_limit(key, _JOIN_PASSWORD_RATE_LIMIT_MAX, _JOIN_PASSWORD_RATE_LIMIT_WINDOW)
    if supplied and _verify_password(supplied, password_hash):
        return
    _record_attempt(key)
    _record_attempt(game_key)
    if len(_rate_limit_attempts.get(game_key, ())) >= _JOIN_PASSWORD_GAME_LIMIT_MAX:
        logger.warning("Game %s: %d wrong join passwords in an hour; joins locked until it passes",
                       game_id, _JOIN_PASSWORD_GAME_LIMIT_MAX)
    raise HTTPException(
        status_code=403,
        detail=(
            f"Game {game_id} is private: ask its creator for the join password."
            if not supplied
            else f"Wrong join password for game {game_id}."
        ),
    )

class DrawVoteRequest(BaseModel):
    """Request model for casting a draw vote for a power."""
    power: str
    vote: bool
    telegram_id: Optional[str] = None  # Optional when using Bearer token (browser)


class ProposeDeadlineRequest(BaseModel):
    """Request model for starting a majority vote on a new deadline."""
    power: str
    # Hours from now; omit (or null) to propose *clearing* the deadline.
    hours: Optional[float] = None
    # How long the vote itself stays open, in hours; omit for no expiry (it
    # then only resolves by majority or being withdrawn).
    vote_hours: Optional[float] = None
    telegram_id: Optional[str] = None


class DeadlineProposalVoteRequest(BaseModel):
    """Request model for voting yes/no on the pending deadline proposal."""
    power: str
    vote: bool
    telegram_id: Optional[str] = None


class WithdrawDeadlineProposalRequest(BaseModel):
    """Request model for the proposer withdrawing their pending deadline proposal."""
    power: str
    telegram_id: Optional[str] = None


class ConcedeRequest(BaseModel):
    """Request model for a power conceding (voluntarily leaving) a game."""
    power: str
    telegram_id: Optional[str] = None  # Optional when using Bearer token (browser)

# --- Game Management Endpoints ---
REQUIRED_POWERS = {"AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"}


@router.post("/games/create")
def create_game(
    req: CreateGameRequest,
    _: None = Depends(require_bot_or_user),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Create a new game. The new engine starts it immediately at S1901M with every
    power's opening units; players then claim powers via join.

    **Authentication is required, deliberately** (G6 decision, recorded
    2026-07-30). An unauthenticated game-creation endpoint is an obvious spam
    vector -- each call writes a `games` row with a full serialized `GameState` --
    and C2 added per-IP rate limiting for exactly that class of abuse. Requiring a
    Bearer token or `X-Bot-Secret` is the safe default for a public HTTP surface,
    and every real caller already has one.

    What actually made this feel like a wart was the *error*: an opaque 401
    "Not authenticated" with no hint that a header was missing. That is fixed in
    `require_bot_or_user`, which now names both accepted credentials.

    ``channel_id`` (bot only: ``/newgame`` in a group) creates the game linked
    to that group, under the same rule as ``POST /games/{id}/channel/link``:
    a group that already has a game moves to this one only when the creator
    plays that game. Otherwise 409, and the new game is deleted again rather
    than left unlinked in the public list. ``replaced_game_id`` names the game
    that lost the group.

    DV4c: a creator who is a person (a Bearer user, or the bot's
    ``telegram_id``) is then seated through the join route's own code, so the
    power assignment, the notifications and the cache invalidation are the
    join's. ``seat`` in the response reports it: ``{"status": "ok" |
    "already_joined", "power": ...}``, or ``{"status": "not_seated", "reason":
    ...}`` with the join's refusal -- the game is created either way. A bare
    ``X-Bot-Secret`` (no ``telegram_id``) creates an ownerless game and seats
    nobody (``seat`` is null).
    """
    if req.channel_id is not None and not (is_bot_secret(x_bot_secret)):
        raise HTTPException(status_code=403, detail="Only the bot creates a game for a Telegram group.")
    if req.phase_length_seconds is not None and req.phase_length_seconds < 0:
        raise HTTPException(
            status_code=400,
            detail="phase_length_seconds must be >= 0 (0 means no automatic deadline)",
        )
    schedule = None
    if req.deadline_schedule:
        try:
            schedule = parse_schedule(req.deadline_schedule, req.deadline_timezone).to_json()
        except ScheduleError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    # The creator, when the caller is a person: a Bearer user, or the bot passing
    # telegram_id. A bare X-Bot-Secret creates an ownerless game.
    creator: Any = None
    creator_id: Optional[int] = None
    if credentials is not None or req.telegram_id:
        creator = resolve_user_or_telegram(credentials, req.telegram_id, bot_secret=x_bot_secret)
        creator_id = int(creator.id)
    _check_creator_power(req, creator is not None)
    if creator_id is not None:
        _check_creation_limits(
            creator_id,
            demo_requested=req.map_name == DEMO_MAP_NAME,
            demo_exempt=req.map_name == DEMO_MAP_NAME and is_bot_secret(x_bot_secret),
        )
    try:
        game_id = game_service.create_game(
            map_name=req.map_name,
            phase_length_seconds=req.phase_length_seconds,
            created_by_user_id=creator_id,
            dummy_powers=req.dummy_powers,
            auto_process=req.auto_process,
            join_password_hash=_checked_join_password(req.join_password),
            deadline_schedule=schedule,
            anonymous=req.anonymous,
            random_powers=req.random_powers,
        )
    except OrderError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if creator_id is not None:
        _record_attempt(f"game_create:{creator_id}")
    result: Dict[str, Any] = {"game_id": game_id}
    if req.channel_id is not None:
        try:
            result["replaced_game_id"] = link_or_409(
                game_id, req.channel_id, req.channel_name, displacer_user_id=creator_id
            )
        except HTTPException:
            db_service.delete_game(int(game_id))
            raise
    result["seat"] = None if creator is None else _seat_creator(
        int(game_id), creator, req.power, x_bot_secret,
        # The bot answers a demo's creator itself, with the start and the phase.
        quiet=req.map_name == "demo" and is_bot_secret(x_bot_secret),
    )
    return result


# EU-M2: what one account may create. A game's board is rewritten on every turn
# and an auto-processing one keeps the scheduler busy, so creation is bounded.
MAX_UNFINISHED_GAMES_PER_CREATOR = 5
GAME_CREATE_RATE_MAX = 10
GAME_CREATE_RATE_WINDOW = 3600  # seconds


def _check_creation_limits(creator_id: int, *, demo_exempt: bool, demo_requested: bool) -> None:
    """Refuse (429) a creator at the cap on unfinished games or the hourly creation
    rate. ``demo_exempt`` is the bot's own demo game (``DEMO_MAP_NAME`` from the bot
    secret): it skips the cap, and real creations do not count demo games, so repeated
    /demo cannot lock a player out. A web caller asking for ``demo`` gets no such
    exemption: it is capped, counting every unfinished game. The attempt is recorded
    by ``_record_game_created``, only once the game exists."""
    if not demo_exempt:
        running = db_service.count_unfinished_games_created_by(
            creator_id, excluding_map=None if demo_requested else DEMO_MAP_NAME
        )
        if running >= MAX_UNFINISHED_GAMES_PER_CREATOR:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"You already run {MAX_UNFINISHED_GAMES_PER_CREATOR} unfinished games: "
                    "finish or end one before creating another."
                ),
            )
    _check_rate_limit(
        f"game_create:{creator_id}", GAME_CREATE_RATE_MAX, GAME_CREATE_RATE_WINDOW,
        detail=f"You have created {GAME_CREATE_RATE_MAX} games in the last hour: please try again later.",
    )


def _check_creator_power(req: CreateGameRequest, has_creator: bool) -> None:
    """Refuse (400), before anything is created, a creator's power that no join
    could take: not a power, a power left to civil disorder, any power in a
    random-powers game, or a power with nobody to seat in it."""
    if req.power is None:
        return
    if not has_creator:
        raise HTTPException(status_code=400, detail="A power is taken by a player: send who is creating the game.")
    if req.random_powers:
        raise HTTPException(
            status_code=400, detail="Powers are assigned at random in this game: create it without choosing one.",
        )
    if req.power.upper() not in REQUIRED_POWERS:
        raise HTTPException(status_code=400, detail=f"Invalid power name: {req.power}")
    if req.power.upper() in {p.upper() for p in req.dummy_powers}:
        raise HTTPException(
            status_code=400,
            detail=f"{req.power.upper()} is left to civil disorder in this game: choose another power.",
        )


SEAT_FAILED = "The server failed while seating you: join the game to take your seat."


def _seat_creator(
    game_id: int, creator: Any, power: Optional[str], x_bot_secret: Optional[str], *, quiet: bool = False
) -> Dict[str, Any]:
    """DV4c: seat the new game's creator through the join path. A refusal
    leaves the game created and is reported as the reason they weren't seated."""
    try:
        # Not in an anonymous game's group: everyone there just watched the
        # creator type /newgame, so "A new player has joined as X" would name
        # the creator's power. The creator's own DM still does.
        joined = _join(game_id, creator, power, None, x_bot_secret, post_join=not is_anonymous(game_id), quiet=quiet)
    except HTTPException as e:
        return {"status": "not_seated", "power": None, "reason": str(e.detail)}
    except SQLAlchemyError:
        # The game exists (and may be linked to a group): a 500 would hide it.
        # Joining again is safe -- a seat already taken answers already_joined.
        scheduler_logger.exception("Failed to seat the creator of game %s", game_id)
        return {"status": "not_seated", "power": None, "reason": SEAT_FAILED}
    return {"status": joined["status"], "power": joined["power"], "reason": None}


@router.post("/games/{game_id}/join_password")
def set_join_password(
    game_id: str,
    req: JoinPasswordRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_admin_token: Optional[str] = Header(None),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Set, change, or (with ``null``) remove a game's join password (W8).

    Creator or admin only; a game with no recorded creator is admin-only.
    Players already seated are unaffected.
    """
    meta = game_service.meta(game_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="Game not found")
    if not is_admin_token(x_admin_token):
        user = resolve_user_or_telegram(credentials, req.telegram_id, bot_secret=x_bot_secret)
        if meta.get("created_by_user_id") is None or int(user.id) != int(meta["created_by_user_id"]):
            raise HTTPException(status_code=403, detail="Only the game's creator can change its join password.")
    game_service.set_join_password_hash(game_id, _checked_join_password(req.join_password))
    invalidate_cache(f"games/{game_id}")
    return {"status": "ok", "private": req.join_password is not None}


@router.post("/games/{game_id}/auto_process")
def set_auto_process(
    game_id: str,
    req: AutoProcessRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_admin_token: Optional[str] = Header(None),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Switch W10's "process as soon as all orders are in" on or off.

    Any player in the game may (or an admin), like setting a deadline: everyone
    is told, and anyone who wants time can raise a wait flag
    (``POST .../wait``). Switching it on processes the turn at once if it is
    already complete.
    """
    game = db_service.get_game_by_game_id(game_id)
    if game is None:
        raise HTTPException(status_code=404, detail="Game not found")
    caller_telegram_id = None
    if not is_admin_token(x_admin_token):
        # A player's switch; an admin keeps control of the DAIDE game's processing.
        api_shared.refuse_if_daide(game_id)
        user = resolve_user_or_telegram(credentials, req.telegram_id, bot_secret=x_bot_secret)
        if db_service.get_player_by_game_id_and_user_id(game_id=int(game.id), user_id=int(user.id)) is None:
            raise HTTPException(status_code=403, detail="You are not a player in this game.")
        caller_telegram_id = getattr(user, "telegram_id", None)
    try:
        game_service.set_auto_process(game_id, req.enabled)
    except GameOverError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    invalidate_cache(f"games/{game_id}")
    notify_players(
        int(game.id),
        (
            f"Game {game_id} now processes each turn as soon as all orders are in. "
            f"Need more time? /notready {game_id}."
        )
        if req.enabled
        else f"Game {game_id} no longer processes turns automatically.",
        exclude_telegram_id=caller_telegram_id,
    )
    processed = api_shared.maybe_auto_process(game_id) if req.enabled else 0
    return {"status": "ok", "auto_process": req.enabled, "auto_processed": processed}


@router.post("/games/{game_id}/wait")
def set_wait_flag(
    game_id: str,
    req: WaitFlagRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Raise (``waiting: true``) or lower this power's wait flag (W10).

    A raised flag stops auto-processing for the current phase ("I'm still
    negotiating"); it is cleared when the turn is processed. It never stops a
    deadline, or a player pressing /processturn. Lowering the last flag
    processes the turn at once if everything else is ready.
    """
    caller_user, _ = _authorize_power(credentials, game_id, req.power, req.telegram_id, x_bot_secret)
    game = db_service.get_game_by_game_id(game_id)
    if game is None:
        raise HTTPException(status_code=404, detail="Game not found")
    power = req.power.upper()
    try:
        waiting, changed = game_service.set_wait(game_id, power, req.waiting)
    except (GameOverError, StaleGameError) as e:  # stale: the phase was processed meanwhile
        raise HTTPException(status_code=409, detail=str(e)) from e
    invalidate_cache(f"games/{game_id}")
    if changed:  # setting a flag that is already set (or clearing one that is not) tells nobody
        label = power_label(game_id, power)
        notify_players(
            int(game.id),
            f"{label} asks game {game_id} to wait before the turn is processed."
            if req.waiting
            else f"{label} is ready in game {game_id}.",
            exclude_telegram_id=_own_telegram_id(caller_user),
        )
    processed = 0 if req.waiting else api_shared.maybe_auto_process(game_id)
    return {"status": "ok", "waiting": waiting, "auto_processed": processed}


@router.post("/games/{game_id}/dummies")
def set_dummy_power(
    game_id: str,
    req: SetDummyRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_admin_token: Optional[str] = Header(None),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Leave ``power`` to civil disorder (``dummy: true``) or open it for a
    player again (``dummy: false``). W9.

    Only the game's creator, or an admin (``X-Admin-Token``), may change it; a
    game with no recorded creator (waiting-list games, older games) is
    admin-only. Only an empty seat can become a dummy.
    """
    meta = game_service.meta(game_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="Game not found")
    api_shared.refuse_if_daide(game_id)
    if not is_admin_token(x_admin_token):
        user = resolve_user_or_telegram(credentials, req.telegram_id, bot_secret=x_bot_secret)
        if meta.get("created_by_user_id") is None or int(user.id) != int(meta["created_by_user_id"]):
            raise HTTPException(status_code=403, detail="Only the game's creator can change its dummy powers.")
    try:
        changed = game_service.set_dummy(game_id, req.power, req.dummy)
    except GameOverError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except OrderError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    invalidate_cache(f"games/{game_id}")
    dummies = changed["dummy_powers"]
    power = req.power.upper()
    # Nobody plays a dummy: no wait flag, draw vote or deadline proposal of the
    # seat's last player may outlive it (EE1). A game the dummy ended needs none.
    proposal = _release_seat(game_id, power) if req.dummy and changed["ended"] is None else None
    if changed["ended"] is not None:
        # The new dummy completed the draw quorum (BZ1) or left only dummies
        # in the game (BZ4): the end is the announcement.
        api_shared.announce_game_left(
            game_id, changed["ended"], cause=f"{power} is now played by civil disorder"
        )
        ending = game_service.ending(game_id)
        winners = ending["winners"] if ending is not None else []
        return {"status": "ok", "dummy_powers": dummies, "ended": changed["ended"], "winners": winners}
    seat_text = (
        f"{power} in game {game_id} is now played by civil disorder."
        if req.dummy
        else f"{power} in game {game_id} is open again -- /join {game_id} to take it."
    )
    notify_players(int(game_id), seat_text)
    post_to_game_group(game_id, seat_text, GroupPost.ROUTINE)
    if proposal == "withdrawn":
        _announce_proposal_released(game_id, power, f"{power} is now played by civil disorder")
    if req.dummy:
        try:  # the last unseated power made a dummy may complete the table (DF3)
            api_shared.announce_game_started(game_id, int(game_id))
        except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
            scheduler_logger.exception("Failed to notify game start")
        # The new dummy may have been the only power the phase needed (BX1),
        # or the last one being waited on (W10).
        api_shared.process_if_phase_needs_nobody(game_id, int(game_id))
        api_shared.maybe_auto_process(game_id)
    return {"status": "ok", "dummy_powers": dummies, "ended": None, "winners": []}


@router.post("/games/add_player", dependencies=[Depends(require_admin)])
def add_player(req: AddPlayerRequest) -> Dict[str, Any]:
    """Create an empty seat row for ``power`` (no user). **Admin only.**

    No client uses it; players take seats with ``/join``. It used to need only a
    login, which let anyone add empty seat rows to any game -- past its join
    password and group rule -- so that every later join claimed a "vacated" seat
    and the game never announced its start or armed its deadline schedule.
    """
    row = db_service.get_game_by_game_id(str(req.game_id))
    if row is None:
        raise HTTPException(status_code=404, detail="Game not found")
    api_shared.refuse_if_daide(str(req.game_id))
    power = req.power.upper()
    if power not in REQUIRED_POWERS:
        raise HTTPException(status_code=400, detail=f"Unknown power {req.power}")
    taken = {p.power_name for p in db_service.get_players_by_game_id(int(row.id))}
    if power in taken:
        raise HTTPException(status_code=400, detail=f"Power {power} already taken")
    player = db_service.create_player(int(row.id), power)
    invalidate_cache(f"games/{req.game_id}")  # the cached /players list must show the seat
    return {"status": "ok", "player_id": getattr(player, "id", None)}


def _own_telegram_id(user: Any) -> Optional[str]:
    """The acting user's linked Telegram id, for skipping their own notification (G3a).

    A player who takes an action gets the outcome in their HTTP response, so
    DM'ing them the same news is noise -- the same reasoning as
    ``process_turn``'s ``exclude_telegram_id``.

    ``user`` is whoever ``_authorize_power`` (``resolve_user_or_telegram``)
    authenticated -- never the request body's ``telegram_id``: a Bearer caller
    can put anyone's id there, and ``resolve_user_or_telegram`` ignores it, so
    reading it here let a web player silence another player's DM (DD1).
    ``None`` (a web user with no linked Telegram) simply excludes nobody.
    """
    tg = getattr(user, "telegram_id", None)
    return str(tg) if tg else None


def _authorize_process_turn(
    game_id: str,
    credentials: Optional[HTTPAuthorizationCredentials],
    x_bot_secret: Optional[str],
    x_admin_token: Optional[str],
    telegram_id: Optional[str] = None,
) -> Optional[str]:
    """Only the game's creator may end its turn early -- plus the bot secret
    and admin-token holders, who are not players.

    Before this, any player seated in the game could (and, before E1d, any
    logged-in stranger): one player pressing "Process turn" turned every other
    player's unsent orders into holds. Turns end at the deadline or, with
    auto-process on, as soon as every order is in; ending one early is the
    creator's call. That applies to a web user (Bearer) and to a Telegram
    player (the bot passes their ``telegram_id``); the bot's demo game is
    created by its player, so it keeps working. A bare bot secret (scripts,
    the demo seeder) is trusted as before. A game nobody created (a
    waiting-list game) can be ended early only by an admin.

    Returns the authorizing player's ``telegram_id`` when the caller is a
    player, else ``None``. The route uses it to skip notifying whoever pressed
    the button -- they get the resolution in their HTTP response instead (G3).
    """
    creator = (game_service.meta(game_id) or {}).get("created_by_user_id")
    refused = HTTPException(
        status_code=403,
        detail=(
            "Only the game's creator can end a turn early. The turn is processed "
            "at the deadline, or as soon as every order is in if auto-process is on."
        ),
    )
    if is_bot_secret(x_bot_secret):
        if not telegram_id:
            return None
        player = db_service.get_user_by_telegram_id(str(telegram_id))
        if player is not None and creator is not None and int(player.id) == int(creator):
            return str(telegram_id)
        raise refused
    if is_admin_token(x_admin_token):
        return None
    user = get_current_user_optional(credentials)
    if user is None:
        raise HTTPException(status_code=403, detail="Not authorized to process this game's turn")
    if creator is None or int(user.id) != int(creator):
        raise refused
    # Direct attribute access, not getattr-with-default: `telegram_id` really is
    # a column on UserModel, and defaulting it to None is what hid this whole
    # bug class in notify_players.
    return str(user.telegram_id) if user.telegram_id else None


def _phase_moved_message(seen: str, now: Optional[str]) -> str:
    """The 409 for processing a phase that is no longer the current one (DD2)."""
    where = f"is now in {now}" if now else "has moved on"
    return (
        f"Phase {seen} has already been processed: the game {where}. "
        "Nothing was processed; check the new board."
    )


@router.post("/games/{game_id}/process_turn")
async def process_turn(
    game_id: str,
    require_all: bool = False,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
    body: Optional[Dict[str, Any]] = Body(None),
) -> Dict[str, Any]:
    """Adjudicate all pending orders and advance the phase.

    ``require_all=true`` refuses (400) unless every power that still controls at
    least one unit has submitted orders this phase; clients that want a hard gate
    on full submission pass it explicitly. Defaults to ``false`` (unchanged
    behaviour) -- the deadline scheduler never passes it, since a missed deadline
    must still process whatever was submitted.

    A game with a power that is neither seated nor a dummy is refused (409,
    naming them) whoever calls -- the full-table rule the auto-process and
    deadline paths share (``api_shared.seats_filled``).

    Only the game's creator (Bearer, or a Telegram player via the bot), the
    bot secret, or an admin-token holder may call this -- see
    ``_authorize_process_turn``. The deadline
    scheduler bypasses this entirely: it calls ``GameService.process_turn``
    directly (``api/shared.py``'s ``process_due_deadlines``), never over HTTP.

    The in-process ``asyncio.Lock`` below only protects against two concurrent
    calls *within this worker*; it does not survive a second uvicorn worker. The
    real cross-process guard is ``expected_phase_code`` in ``GameService.process_turn``
    -> ``GameRepo.save_state``, which raises ``StaleGameError`` (surfaced here as
    409) if another process already advanced the phase.

    The route pins the phase it reads before processing (DD2), and a client may
    pin the one it saw by sending ``{"expected_phase_code": "S1901M"}``: if the
    game is no longer in that phase the answer is 409 with ``X-Error-Code:
    phase_moved`` and nothing is processed.
    """
    if not game_service.exists(game_id):
        raise HTTPException(status_code=404, detail="Game not found")
    caller_telegram_id = _authorize_process_turn(
        game_id, credentials, x_bot_secret, x_admin_token, (body or {}).get("telegram_id")
    )
    row = db_service.get_game_by_game_id(game_id)
    loaded = game_service.load(game_id)
    finished = loaded is not None and loaded.state.status is GameStatus.COMPLETED
    # A finished game is refused by the service with its own reason; seats no
    # longer matter.
    unseated = (
        api_shared.unseated_powers(game_id, int(row.id)) if row is not None and not finished else []
    )
    if unseated:
        # BA6: no power may be left without a player or dummy status.
        # The detail stays a sentence (the bot shows it as is); the header is the
        # stable name a client switches on.
        raise HTTPException(
            status_code=409,
            detail=api_shared.unseated_message(unseated),
            headers={"X-Error-Code": "seats_unfilled"},
        )
    if require_all:
        status = game_service.orders_status(game_id)
        if status and status["missing"]:
            raise HTTPException(
                status_code=400,
                detail=f"Not all powers have submitted orders: missing {status['missing']}",
            )
    prev_view = game_service.view(game_id)
    prev_phase_code = prev_view["phase"] if prev_view else None
    # DD2: the phase is pinned. A client that saw an older phase than the one
    # stored (the deadline scheduler processed it while the creator was
    # confirming) is refused rather than handed an adjudication of a phase
    # nobody has ordered for. Without a client phase the route still pins the
    # one it read above, so a commit between that read and the process below
    # is a 409 too, and ``after_turn_processed`` never reports the wrong
    # previous phase.
    client_phase = (body or {}).get("expected_phase_code")
    if client_phase is not None and str(client_phase) != prev_phase_code:
        raise HTTPException(
            status_code=409,
            detail=_phase_moved_message(str(client_phase), prev_phase_code),
            headers={"X-Error-Code": "phase_moved"},
        )
    lock = get_process_turn_lock(game_id)
    if lock.locked():
        raise HTTPException(status_code=409, detail="Turn processing already in progress for this game")
    own_results: list[str] = []
    async with lock:
        try:
            turn_result = game_service.process_turn(game_id, expected_phase_code=prev_phase_code)
        except StaleGameError as e:
            current = game_service.view(game_id)
            now_phase = current["phase"] if current else None
            if now_phase == prev_phase_code:
                # Still this phase: its inputs kept changing mid-adjudication.
                raise HTTPException(status_code=409, detail=str(e)) from e
            raise HTTPException(
                status_code=409,
                detail=_phase_moved_message(prev_phase_code or "?", now_phase),
                headers={"X-Error-Code": "phase_moved"},
            ) from e
        except GameOverError as e:
            # The game has ended. Before this guard, processing a finished game "succeeded" with an
            # empty resolution and then DMed every player "turn processed".
            raise HTTPException(status_code=409, detail=str(e)) from e
    row = db_service.get_game_by_game_id(game_id)
    if row is not None:
        # Snapshot, cache, deadline, wait flags, DAIDE and the notification
        # fan-out -- shared with the deadline scheduler and W10's
        # auto-processing so the three triggers cannot drift apart. The caller
        # is left out of the DMs: the resolution is in their response below.
        api_shared.after_turn_processed(
            game_id,
            int(row.id),
            prev_phase_code=prev_phase_code,
            trigger="manual",
            exclude_telegram_id=caller_telegram_id,
            caller_lines=own_results,
            had_deadline=bool(turn_result.get("deadline_spent")),
        )
        # A next phase with nothing for a human to order runs now under
        # auto-process (W10) -- nothing else would trigger it.
        api_shared.maybe_auto_process(game_id)
    # The phase the game is in now: past any that needed nobody (BV2) or that
    # auto-processing ran.
    now_view = game_service.view(game_id)
    return {
        "status": "ok",
        "phase": now_view["phase"] if now_view else turn_result["phase"],
        "game_status": now_view["status"] if now_view else turn_result["status"],
        "resolution": turn_result["resolution"],
        "results": own_results,
    }


@router.get("/games/{game_id}/state", dependencies=[Depends(require_game_reader)])
@cached_response(ttl=30, key_params=["game_id"])
def get_game_state(game_id: str) -> Dict[str, Any]:
    """Current game state in the new GameState-native shape (see GameService.view)."""
    view = game_service.view(game_id)
    if view is None:
        raise HTTPException(status_code=404, detail="Game not found")
    return view

@router.get("/games/{game_id}/last_resolution", dependencies=[Depends(require_game_reader)])
def get_last_resolution(game_id: str) -> Dict[str, Any]:
    """The most recently adjudicated turn's per-order outcomes.

    A page reload loses whatever ``process_turn`` returned inline (see its
    ``resolution`` field); this is how a client re-fetches it afterwards.
    404 when the game doesn't exist; ``{"results": []}`` when it exists but no
    turn has been processed yet. See ``GameService.last_resolution_view`` for
    the payload shape -- the canonical ``engine.serialization.resolution_to_dict``
    fields (``order``, ``result``, ``dislodged``, ``retreat_options``) per entry,
    plus convenience ``power``/``order_str`` fields so a client can answer "what
    happened to my orders?" without re-deriving adjudication.
    """
    view = game_service.last_resolution_view(game_id)
    if view is None:
        raise HTTPException(status_code=404, detail="Game not found")
    row = db_service.get_game_by_game_id(game_id)
    if row is not None and view["results"]:
        seated = {
            str(p.power_name).upper() for p in db_service.get_players_by_game_id(int(row.id)) if p.user_id is not None
        }
        unordered = game_service.unordered_powers(game_id, seated)
        if unordered is not None:
            view["unordered"] = unordered
    return view


@router.get("/games/{game_id}/orders_status", dependencies=[Depends(require_game_reader)])
def get_orders_status(game_id: str) -> Dict[str, Any]:
    """Which powers have submitted orders for the current phase, and which are
    still outstanding. Powers of eliminated/no-unit players are never "missing"
    (there is nothing for them to order). Used by ``require_all=true`` on
    ``process_turn`` and by the Telegram ``/status`` command.

    ``unseated`` lists the powers with neither a seat nor dummy status (BA6):
    while it is not empty no turn is processed, so the bot's "Process turn"
    does not ask whether to go ahead without the missing orders."""
    status = game_service.orders_status(game_id)
    row = db_service.get_game_by_game_id(game_id)
    if status is None or row is None:
        raise HTTPException(status_code=404, detail="Game not found")
    return {
        **status,
        "unseated": api_shared.unseated_powers(game_id, int(row.id)),
        # Conceded or wiped out (empty once the game has ended).
        "eliminated": sorted(game_service.eliminated_powers(game_id)),
    }

@router.post("/games/{game_id}/draw_vote")
def submit_draw_vote(
    game_id: str,
    req: DrawVoteRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Cast this power's yes/no draw vote for the current phase.

    Only the assigned user for ``power`` may vote it (same auth check as order
    submission). If this vote reaches quorum -- every non-eliminated power that
    still has a unit has now voted yes -- the game is finalized as a draw
    immediately; the response's ``quorum_reached``/``game_status`` reflect that.
    """
    caller_user, _ = _authorize_power(credentials, game_id, req.power, req.telegram_id, x_bot_secret)
    if not game_service.exists(game_id):
        raise HTTPException(status_code=404, detail="Game not found")
    api_shared.require_started(game_id)
    try:
        result = game_service.submit_draw_vote(
            game_id, req.power, req.vote, absent=api_shared.daide_unheld_powers(game_id)
        )
    except OrderError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except (StaleGameError, GameOverError) as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    row = db_service.get_game_by_game_id(game_id)
    if row is not None:
        result["vacant"] = api_shared.vacant_voters(
            game_id, int(row.id), set(result.get("required") or ()) - set(result.get("votes") or ())
        )
    api_shared.after_draw_vote(
        game_id, req.power, req.vote, result,
        exclude_telegram_id=_own_telegram_id(caller_user),
    )
    return result


@router.get("/games/{game_id}/draw_vote_status", dependencies=[Depends(require_game_reader)])
def draw_vote_status(game_id: str) -> Dict[str, Any]:
    """Who's voted yes to draw this phase, how many are needed, and whether
    quorum is reached. Read-only, no auth required (same as other status-read
    endpoints, e.g. ``/orders_status``)."""
    status = game_service.get_draw_votes(game_id, absent=api_shared.daide_unheld_powers(game_id))
    if status is None:
        raise HTTPException(status_code=404, detail="Game not found")
    row = db_service.get_game_by_game_id(game_id)
    status["vacant"] = (
        api_shared.vacant_voters(game_id, int(row.id), status["missing"]) if row is not None else []
    )
    return status


@router.post("/games/{game_id}/concede")
def concede_game(
    game_id: str,
    req: ConcedeRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """A single power voluntarily leaves the game. Only the assigned user for
    ``power`` may concede it. Unlike a draw vote, this does not end the game --
    the remaining powers play on; the conceding power's units are removed and
    it is picked up by the normal elimination check once it also holds no
    supply centers."""
    caller_user, _ = _authorize_power(credentials, game_id, req.power, req.telegram_id, x_bot_secret)
    if not game_service.exists(game_id):
        raise HTTPException(status_code=404, detail="Game not found")
    api_shared.require_started(game_id)
    label = power_label(game_id, req.power)
    try:
        result = game_service.concede(game_id, req.power)
    except OrderError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except (GameOverError, StaleGameError) as e:
        # Stale: the turn was processed while this request was in flight.
        raise HTTPException(status_code=409, detail=str(e)) from e
    invalidate_cache(f"games/{game_id}")
    caller = _own_telegram_id(caller_user)
    row = db_service.get_game_by_game_id(game_id)
    ended_game = result.pop("ended_game")
    if result["game_status"] == "COMPLETED":
        # BL2: one power is left, and the game is over with it as the winner
        # (BL6: or none is, BZ4: or only dummies are, and nobody wins; BZ1: or
        # the draw votes cast are now the whole quorum). Announced once, by the
        # concession that ended it: another conceding at the same moment
        # returns the ended game without a second notice.
        if ended_game:
            api_shared.announce_game_left(
                game_id, result["how"], cause=f"{label} has conceded", exclude_telegram_id=caller
            )
        result["auto_processed"] = False
        return result

    # G3a: a power leaving changes the board for everyone -- its units come off
    # immediately -- and used to be invisible until somebody looked. Not a
    # turn-processed event (the game continues), so a plain `notify_players`
    # rather than the `notify_turn_processed` fan-out.
    try:
        if row is not None:
            text = (
                f"{label} has conceded and left game {game_id}. "
                f"Its units have been removed and its supply centres are now neutral; "
                f"the remaining powers play on."
            )
            notify_players(int(row.id), text, exclude_telegram_id=caller)
            # CL5: the group sees the units vanish too. Only here: a concession
            # that ended the game returned above, and its ending post says why.
            post_to_game_group(game_id, f"🏳️ {text}", GroupPost.IMPORTANT)
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify concession for game %s", game_id)
    # The leaver may have been the only power the phase needed (BX1), or the
    # last one the turn was waiting on (W10).
    processed = api_shared.process_if_phase_needs_nobody(game_id, int(row.id)) if row is not None else 0
    result["auto_processed"] = processed + api_shared.maybe_auto_process(game_id)
    return result


@router.get("/games")
def list_games(x_bot_secret: Optional[str] = Header(None)) -> Dict[str, Any]:
    """List all games with basic info and player count. The DAIDE listener's
    game is left out: it cannot be joined over HTTP (DD2).

    **A game that belongs to a Telegram group is listed only to the bot** (with
    its ``channel_id``), which shows it only to that group's members: players
    see only games from groups they are in. The web list leaves them out; a web
    user still sees the group games they play in, via ``/users/me/games``.
    """
    bot = is_bot_secret(x_bot_secret)
    games = db_service.get_all_games()
    result: list[dict[str, Any]] = []
    for g in games:
        if g.channel_id and not bot:
            continue
        if g.daide:
            # DD2: the DAIDE listener's game is played by DAIDE clients, and
            # every HTTP seat or power write to it is refused, so it is not
            # offered for joining.
            continue
        players = db_service.get_players_by_game_id(int(g.id))  # type: ignore
        result.append({
            "id": g.id,
            "map_name": g.map_name,
            "game_id": getattr(g, 'game_id', None),
            # The model's columns, read directly: ``getattr(g, 'year', 1901)``
            # named columns that do not exist, so every game listed as
            # Spring 1901 whatever its real phase.
            "current_turn": g.current_turn,
            "current_year": g.current_year,
            # Season and phase type come from the board itself (4.0.0 dropped
            # the two columns that copied them): "Spring"/"Movement" as before.
            "current_season": str((g.state_json or {}).get("season", "SPRING")).capitalize(),
            "current_phase": str((g.state_json or {}).get("phase_type", "MOVEMENT")).capitalize(),
            "phase_code": g.phase_code,
            "status": g.status,
            # Seats a person holds now: a seat its player quit keeps its row
            # (with no user) until someone takes it over.
            "player_count": sum(1 for p in players if p.user_id is not None),
            # Seats a human can hold: 7 minus the civil-disorder dummies (W9).
            "max_players": len(REQUIRED_POWERS) - len(g.dummy_powers or []),
            "dummy_powers": sorted(g.dummy_powers or []),
            "private": g.join_password_hash is not None,  # W8; never the hash
            "anonymous": bool(g.anonymous),
            "random_powers": bool(g.random_powers),
            # An anonymous game says which seats are held, never by whom.
            "players": [
                {
                    "power": p.power_name,
                    "seated": p.user_id is not None,
                    "user_id": None if g.anonymous else p.user_id,
                }
                for p in players
            ],
            **({"channel_id": g.channel_id} if bot else {}),
        })
    return {"games": result}

@router.get("/games/{game_id}/players", dependencies=[Depends(require_game_reader)])
@cached_response(ttl=60, key_params=["game_id"])
def get_players(game_id: str) -> List[Dict[str, Any]]:
    """A game's seats. An anonymous game says which are held, never by whom
    (``api.shared.player_rows``)."""
    game = db_service.get_game_by_game_id(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    return player_rows(game)



def _take_chosen_seat(game_id: int, user_id: int, power: str) -> Any:
    """Seat ``user_id`` in ``power``, or 409 if someone holds it. Returns the
    vacant seat row it took over, or None for a new seat.

    A seat row with no user is *vacant* (its player quit, or an admin marked it
    inactive): joining it is the ordinary way back in -- the web client lists
    such seats as "Open", and /replace is the same operation under another name.
    Both writes are race-safe: a vacant seat is claimed only while still vacant,
    and a new seat row is unique per (game, power). Whoever loses a
    simultaneous join is told the power is taken, not that they joined.
    """
    taken = db_service.get_player_by_game_id_and_power(game_id=game_id, power=power)
    if taken is not None and taken.user_id is not None:
        raise HTTPException(status_code=409, detail="Power already taken")
    if taken is not None:
        try:
            claimed = db_service.claim_vacant_seat(int(taken.id), user_id, refuse_dummy=True)  # type: ignore
        except DummySeatError as e:
            raise _dummy_seat_conflict(power, game_id) from e
        if not claimed:
            raise HTTPException(status_code=409, detail="Power already taken")
        return taken
    # Assign the power to this user (players table only; state is engine-owned).
    try:
        db_service.create_player(game_id, power, user_id=user_id, refuse_dummy=True)
    except IntegrityError as e:
        raise HTTPException(status_code=409, detail="Power already taken") from e
    except DummySeatError as e:
        raise _dummy_seat_conflict(power, game_id) from e
    return None


def _take_random_seat(game_id: int, user_id: int, dummy_powers: List[str]) -> tuple[str, Any]:
    """Seat ``user_id`` in a random open power of a random-powers game.

    Returns ``(power, vacant seat row taken over or None)``, like
    ``_take_chosen_seat``. The open powers are tried in a random order, so a
    join that loses a race for one seat moves on to the next instead of failing.
    """
    seats = {str(p.power_name): p for p in db_service.get_players_by_game_id(game_id)}
    open_powers = [
        p for p in sorted(REQUIRED_POWERS)
        if p not in dummy_powers and (p not in seats or seats[p].user_id is None)
        and not game_service.is_eliminated(str(game_id), p)
    ]
    secrets.SystemRandom().shuffle(open_powers)
    for power in open_powers:
        seat = seats.get(power)
        if seat is not None:
            try:
                if db_service.claim_vacant_seat(int(seat.id), user_id, refuse_dummy=True):  # type: ignore
                    return power, seat
            except DummySeatError:  # made a dummy since the list was read
                pass
            continue
        try:
            db_service.create_player(game_id, power, user_id=user_id, refuse_dummy=True)
        except (IntegrityError, DummySeatError):
            continue
        return power, None
    raise HTTPException(status_code=409, detail=f"Game {game_id} is full: every power is taken.")


@router.post("/games/{game_id}/join")
def join_game(
    game_id: int,
    req: JoinGameRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    # The path is the single source of truth for which game this is. A body
    # `game_id` that disagrees with it is rejected rather than ignored: silently
    # accepting a mismatch was the one behaviour G6 ruled out, because it makes a
    # client bug look like a working request that joined the wrong game.
    if req.game_id is not None and int(req.game_id) != int(game_id):
        raise HTTPException(
            status_code=400,
            detail=(
                f"game_id in body ({req.game_id}) does not match the URL ({game_id}). "
                f"The body field is optional -- omit it and the path is used."
            ),
        )
    user = resolve_user_or_telegram(credentials, req.telegram_id, bot_secret=x_bot_secret)
    # The bot's own reply already says "You joined"; a join from the web has no
    # such reply, so only the bot's request drops the DM.
    bot_made_it = bool(req.telegram_id) and api_shared.is_bot_secret(x_bot_secret)
    return _join(game_id, user, req.power, req.join_password, x_bot_secret, reply_covers_dm=bot_made_it)


def _join(
    game_id: int, user: Any, wanted_power: Optional[str], join_password: Optional[str], x_bot_secret: Optional[str],
    *, post_join: bool = True, quiet: bool = False, reply_covers_dm: bool = False,
) -> Dict[str, Any]:
    """Seat ``user`` in game ``game_id``: the whole join, checks, seat write,
    notifications and cache invalidation included. ``POST /games/{id}/join``
    and ``POST /games/create`` (DV4c: the creator is seated like any joiner)
    both run it. ``post_join=False`` leaves out the "has joined as" line in
    the game's group. ``quiet=True`` leaves out the joiner's own DMs (joined, started):
    the caller's reply tells them. ``reply_covers_dm=True`` drops only the
    "You have joined" DM (the bot's reply says it), keeping the "started" one. Raises HTTPException when the user can't be seated."""
    api_shared.refuse_if_daide(str(game_id))
    _require_group_join_via_bot(str(game_id), user, x_bot_secret)
    view = game_service.view(str(game_id))
    random_powers = bool(view and view.get("random_powers"))
    if random_powers:
        if wanted_power is not None:
            raise HTTPException(
                status_code=400,
                detail=f"Powers are assigned at random in game {game_id}: join without choosing one.",
            )
    elif wanted_power is None:
        raise HTTPException(status_code=400, detail="Choose a power to join as.")
    elif wanted_power.upper() not in REQUIRED_POWERS:
        raise HTTPException(status_code=400, detail=f"Invalid power name: {wanted_power}")
    _refuse_if_ended(view, game_id)
    if wanted_power is not None:
        _refuse_if_dummy(view, wanted_power, game_id)
    # Check if already joined
    existing = db_service.get_player_by_game_id_and_user_id(game_id=game_id, user_id=int(user.id))  # type: ignore
    if existing:
        return {"status": "already_joined", "player_id": existing.id, "power": existing.power_name}
    if wanted_power is not None:
        # BL2: a conceded power's seat is dead; taking it back revives nothing.
        api_shared.require_not_eliminated(str(game_id), wanted_power, "its seat cannot be taken")
    _require_join_password(str(game_id), user, join_password)
    try:
        if random_powers:
            power, taken = _take_random_seat(game_id, int(user.id), (view or {}).get("dummy_powers", []))
        else:
            power = str(wanted_power).upper()
            taken = _take_chosen_seat(game_id, int(user.id), power)
    except SeatHeldError as e:
        # A simultaneous join by the same user (a double-click, the web and the
        # bot at once) seated them first: the check above ran before that seat
        # existed, and the seat write re-checks under the game-row lock (DY1).
        return {"status": "already_joined", "player_id": e.player_id, "power": e.power}
    # Notification logic (only if user has telegram_id)
    telegram_id_val = getattr(user, "telegram_id", None)
    # Get player model for return value
    player_model = db_service.get_player_by_game_id_and_power(game_id=game_id, power=power)
    player_id = player_model.id if player_model else user.id
    try:
        # A join is one line in the group, not a DM to every seated player (seven
        # joins sent 21). Players are DMed when the table fills, below.
        who = "A new player" if is_anonymous(game_id) else display_name(user, "A new player")
        if post_join:
            post_to_game_group(game_id, f"{who} has joined game {game_id} as {power}.", GroupPost.ROUTINE)
        if taken is not None:
            # A vacated seat filled mid-game: the table is told by DM too, as a game
            # without a group would otherwise never hear of it.
            game = db_service.get_game_by_game_id(str(game_id))
            if game is not None:
                notify_players(int(game.id), f"{who} has joined game {game_id} as {power}.", exclude_telegram_id=telegram_id_val)
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify players of join event")
    # Game start notification
    announced = False
    try:
        game = db_service.get_game_by_id(int(game_id)) if isinstance(game_id, int) else db_service.get_game_by_game_id(str(game_id))  # type: ignore
        # Dummies fill their seats too (W9): 5 humans + 2 dummies is a full game.
        # The start is announced once per game, whichever write completed the table.
        if game is not None:
            announced = api_shared.announce_game_started(
                str(game_id), int(game.id), skip_telegram_id=str(telegram_id_val) if quiet and telegram_id_val else None
            )
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify game start")
    if telegram_id_val and not announced and not quiet and not reply_covers_dm:
        # The joiner who fills the table gets the "has started" DM instead: it
        # says everything this one does.
        hidden = " It is anonymous: the other players know you only as your power." if is_anonymous(game_id) else ""
        notify_user(telegram_id_val, f"You have joined game {game_id} as {power}.{hidden}", game_buttons(game_id))
    invalidate_cache(f"games/{str(game_id)}")
    if telegram_id_val:
        # The bot resolves "which game am I in" from this list right after a join.
        invalidate_cache(f"users/{telegram_id_val}")
    if taken is None:
        # The seat that completes the table may leave a phase that needs nobody
        # free to run (BX1): one reached while a seat stood open.
        filled = db_service.get_game_by_game_id(str(game_id))
        if filled is not None:
            api_shared.process_if_phase_needs_nobody(str(game_id), int(filled.id))
    return {"status": "ok", "player_id": player_id, "power": power, "anonymous": bool(is_anonymous(game_id))}

def _release_seat(game_id: Any, power: str) -> Optional[str]:
    """Clear what ``power``'s player left behind when the seat is vacated or
    made a dummy: its wait flag and draw vote (``GameService.release_seat``)
    and its part in a pending deadline proposal (withdrawn if it proposed it,
    its vote dropped otherwise). Pending orders stay: they stand for the turn.

    Returns ``"withdrawn"`` when a proposal was withdrawn -- the caller
    announces it, after its own notice -- else ``None``."""
    game_service.release_seat(str(game_id), power)
    try:
        proposal = api_shared.release_deadline_proposal(str(game_id), power)
    except api_shared.DeadlineProposalError:  # the game row is gone
        proposal = None
    invalidate_cache(f"games/{game_id}")
    return "withdrawn" if proposal == "withdrawn" else None


def _announce_proposal_released(game_id: Any, label: str, because: str) -> None:
    """Tell the table a deadline proposal ended with its proposer's seat (the
    earlier "Vote with the buttons below" DM still has live buttons)."""
    notify_players(
        int(game_id),
        f"{label}'s proposal to change the deadline of game {game_id} was withdrawn because "
        f"{because}; nothing changed.",
        skip_out=True,
    )


def _hours_text(hours: float) -> str:
    """``48.0`` as ``48h``, ``1.5`` as ``1.5h``."""
    return f"{hours:g}h"


@router.post("/games/{game_id}/quit")
def quit_game(
    game_id: int,
    req: QuitGameRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    user = resolve_user_or_telegram(credentials, req.telegram_id, bot_secret=x_bot_secret)
    # If power is specified, check that user owns that power
    if req.power:
        player = db_service.get_player_by_game_id_and_power(game_id=game_id, power=req.power)
        if player is None:
            raise HTTPException(status_code=404, detail="Power not found in game")
        if player.user_id is None or int(player.user_id) != int(user.id):  # type: ignore
            raise HTTPException(status_code=403, detail="You are not authorized to quit this power.")
    else:
        # If no power specified, find player by user_id
        player = db_service.get_player_by_game_id_and_user_id(game_id=game_id, user_id=int(user.id))  # type: ignore
        if player is None:
            raise HTTPException(status_code=404, detail="Player not found in game")
    if (game_service.meta(str(game_id)) or {}).get("status") == "completed":
        raise HTTPException(status_code=409, detail=f"Game {game_id} is already over; there is no seat to quit.")
    power_name = str(getattr(player, "power_name", None) or getattr(player, "power", None))
    # Vacate the seat: user_id -> NULL, is_active -> False, one commit.
    db_service.assign_player_seat(int(player.id), None, False)
    # The quitter's wait flag, draw vote and deadline-proposal part leave with
    # them: left behind, nobody could lower the flag and the vote counted for
    # whoever took the seat next (EE1/EE2). Their orders stand.
    proposal = _release_seat(game_id, power_name)
    telegram_id_val = getattr(user, "telegram_id", None)
    if telegram_id_val:
        invalidate_cache(f"users/{telegram_id_val}")
    invalidate_cache(f"games/{game_id}")  # the cached /players list must not show them
    # Notification logic (only if user has telegram_id)
    if telegram_id_val:
        notify_user(telegram_id_val, f"You have quit game {game_id}.")
    try:
        label = power_label(game_id, power_name, user)
        if game_service.is_eliminated(str(game_id), power_name):
            # Nothing to fill, and no draw vote to wait for: say only who left.
            text = f"{label} (eliminated) has left game {game_id}."
        else:
            # The vote is cleared with the seat, and a vacant seat stays in the
            # draw quorum: its vote is needed again from whoever takes it.
            text = (
                f"{label} has left game {game_id}. "
                f"{api_shared.vacant_seat_hint(str(game_id), [power_name])} "
                "Until then its draw vote is still needed."
            )
        notify_players(game_id, text)
        post_to_game_group(game_id, text, GroupPost.ROUTINE)
        if proposal == "withdrawn":
            _announce_proposal_released(game_id, label, "its player left the game")
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify players of quit event")
    # The flag just lowered may have been the last thing the turn waited on (W10).
    api_shared.maybe_auto_process(str(game_id))
    return {"status": "ok"}

def _refuse_if_ended(view: Optional[Dict[str, Any]], game_id: Any) -> None:
    """A finished game has no seat to fill: /join and /replace both refuse."""
    if view is not None and view["status"] == "COMPLETED":
        raise HTTPException(status_code=409, detail=f"Game {game_id} has ended; it cannot be joined.")


def _refuse_if_dummy(view: Optional[Dict[str, Any]], power: str, game_id: Any) -> None:
    """A dummy is played by civil disorder: /join and /replace both refuse its
    seat. Checked early for the plain case; the seat write checks again under
    the game-row lock (``refuse_dummy``), for a seat made a dummy meanwhile."""
    if view is not None and power.upper() in view.get("dummy_powers", []):
        raise _dummy_seat_conflict(power, game_id)


def _dummy_seat_conflict(power: str, game_id: Any) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=(
            f"{power.upper()} is played by civil disorder in game {game_id}; "
            f"the game's creator can open it."
        ),
    )


@router.post("/games/{game_id}/replace")
def replace_player(
    game_id: int,
    req: ReplacePlayerRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Replace a vacated power in a game."""
    user = resolve_user_or_telegram(credentials, req.telegram_id, bot_secret=x_bot_secret)
    api_shared.refuse_if_daide(str(game_id))
    _require_group_join_via_bot(str(game_id), user, x_bot_secret)
    view = game_service.view(str(game_id))
    _refuse_if_ended(view, game_id)
    _refuse_if_dummy(view, req.power, game_id)
    if (game_service.meta(str(game_id)) or {}).get("random_powers"):
        # Picking the seat to take over would sidestep the draw: /join
        # takes over a vacant seat too, at random.
        raise HTTPException(
            status_code=400,
            detail=f"Powers are assigned at random in game {game_id}: use join, which seats you in an open power.",
        )
    # Find the player slot for this power
    player = db_service.get_player_by_game_id_and_power(game_id=game_id, power=req.power)
    if player is None:
        raise HTTPException(status_code=404, detail="Power not found in game")
    api_shared.require_not_eliminated(str(game_id), req.power, "its seat cannot be taken")
    # Only allow replacement if user_id is None and is_active is False
    if player.user_id is not None:
        raise HTTPException(status_code=400, detail="Power is already assigned to a user. Only unassigned, inactive powers can be replaced.")
    if getattr(player, 'is_active', True) is True:
        raise HTTPException(status_code=400, detail="Power is not inactive and cannot be replaced. Only inactive/vacated powers can be replaced.")
    # Check if user is already in the game
    already_in_game = db_service.get_player_by_game_id_and_user_id(game_id=game_id, user_id=int(user.id))  # type: ignore
    if already_in_game:
        raise HTTPException(status_code=400, detail="User is already in the game")
    _require_join_password(str(game_id), user, req.join_password)
    # Fill the seat -- only if nobody took it since the checks above.
    try:
        claimed = db_service.claim_vacant_seat(int(player.id), int(user.id), refuse_dummy=True)  # type: ignore
    except DummySeatError as e:
        raise _dummy_seat_conflict(req.power, game_id) from e
    except SeatHeldError as e:
        # Seated by a simultaneous join or replace since the check above (DY1).
        raise HTTPException(status_code=409, detail="User is already in the game") from e
    if not claimed:
        raise HTTPException(status_code=409, detail="Someone else has just taken this power.")
    telegram_id_val = getattr(user, "telegram_id", None)
    if telegram_id_val:
        invalidate_cache(f"users/{telegram_id_val}")
    invalidate_cache(f"games/{game_id}")
    try:
        who = "A new player" if is_anonymous(game_id) else display_name(user, "A new player")
        notify_players(
            game_id,
            f"{who} has taken over "
            f"{req.power.upper()} in game {game_id}.",
            exclude_telegram_id=telegram_id_val,
        )
        post_to_game_group(
            game_id,
            f"{power_label(game_id, req.power, user)} has taken over a vacant seat in game {game_id}.",
            GroupPost.ROUTINE,
        )
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify replacement for game %s", game_id)
    return {"status": "ok", "message": "Player replaced successfully"}

@router.post("/games/{game_id}/players/{power}/mark_inactive")
def mark_player_inactive(
    game_id: int, power: str, x_admin_token: Optional[str] = Header(None)
) -> Dict[str, Any]:
    """Admin endpoint to mark a player as inactive (for replacement); the token
    is the ``X-Admin-Token`` header, like every other admin route."""
    if not is_admin_token(x_admin_token):
        raise HTTPException(status_code=403, detail="Invalid admin token")
    player = db_service.get_player_by_game_id_and_power(game_id=game_id, power=power)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")
    if getattr(player, 'is_active', True) is False and player.user_id is None:
        return {"status": "already_inactive"}
    vacated_user = db_service.get_user_by_id(int(player.user_id)) if player.user_id is not None else None
    db_service.assign_player_seat(int(player.id), None, False)
    proposal = _release_seat(game_id, power)  # as a quit does
    if vacated_user is not None and vacated_user.telegram_id:
        invalidate_cache(f"users/{vacated_user.telegram_id}")  # the seat left their game list
    invalidate_cache(f"games/{game_id}")
    if game_service.is_eliminated(str(game_id), power):
        text = f"{power.upper()} (eliminated) has been marked inactive by admin."
    else:
        text = f"{power.upper()} has been marked inactive by admin and is eligible for replacement."
    notify_players(game_id, text)
    post_to_game_group(game_id, text, GroupPost.ROUTINE)
    if proposal == "withdrawn":
        _announce_proposal_released(game_id, power.upper(), "its player was marked inactive")
    api_shared.maybe_auto_process(str(game_id))
    return {"status": "ok", "game_id": game_id, "power": power}

def _refuse_deadline_change_if_over(game: Any) -> None:
    """A finished game takes no writes (Track L); a deadline or a vote on one
    would only send players "deadline set" news about a game that is over."""
    if getattr(game, "status", None) == "completed":
        raise HTTPException(status_code=409, detail="Game is over; its deadline can no longer be changed.")


def _deadline_text(iso_value: Optional[str], game_id: str) -> str:
    if not iso_value:
        return api_shared.format_deadline_utc(None)
    return api_shared.format_scheduled_deadline(datetime.fromisoformat(iso_value), api_shared.game_schedule(game_id))


@router.get("/games/{game_id}/deadline", dependencies=[Depends(require_game_reader)])
def get_deadline(game_id: str) -> Dict[str, Any]:
    """Get the current deadline for a game, and any pending majority-vote
    proposal to change it (see ``POST .../deadline/propose``)."""
    game = db_service.get_game_by_game_id(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    deadline_value = getattr(game, 'deadline', None)
    proposal = db_service.get_pending_deadline_proposal(game_id)
    pending_proposal = None
    # Game end has several paths (draw, victory, last power standing) and none
    # clears the proposal row, so a finished game reports none here instead.
    if proposal is not None and getattr(game, "status", None) != "completed":
        active = game_service.active_powers(game_id) or frozenset()
        pending_proposal = api_shared.deadline_proposal_view(proposal, active)
    return {
        "status": "ok",
        "deadline": api_shared.utc_iso(deadline_value),
        "game_status": getattr(game, "status", None),
        # The recurring length a caller can arm a deadline from via this
        # route's POST; None means the default, 0 means none was set.
        "phase_length_seconds": getattr(game, "phase_length_seconds", None),
        # The weekly schedule that arms each phase's deadline, or None.
        "schedule": api_shared.schedule_view(api_shared.game_schedule(game_id)),
        "pending_proposal": pending_proposal,
    }


@router.post("/games/{game_id}/deadline/propose")
def propose_deadline(
    game_id: str,
    req: ProposeDeadlineRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Start a majority vote to change (``hours``) or clear (omit ``hours``)
    the deadline. Only the assigned user for ``power`` may propose for it.

    Resolves on the spot if the proposer alone is already a majority
    (single-active-power edge case); otherwise stays pending until
    ``POST .../deadline/vote`` reaches one, its own ``vote_hours`` expires, or
    the proposer withdraws it via ``POST .../deadline/withdraw``.
    """
    caller_user, _ = _authorize_power(credentials, game_id, req.power, req.telegram_id, x_bot_secret)
    game = db_service.get_game_by_game_id(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    _refuse_deadline_change_if_over(game)
    try:
        result = api_shared.propose_deadline(
            game_id, int(game.id), req.power, req.hours, req.vote_hours
        )
    except api_shared.DeadlineProposalError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    invalidate_cache(f"games/{game_id}")
    try:
        if result["status"] == "accepted":
            notify_players(
                int(game.id),
                f"{power_label(game_id, req.power)}'s deadline proposal for game {game_id} was accepted "
                f"immediately (they're the only active power): deadline now "
                f"{_deadline_text(result['deadline'], game_id)}.",
                exclude_telegram_id=_own_telegram_id(caller_user),
                skip_out=True,
            )
        else:
            needed = result["needed_for_majority"]
            what = (
                f"a {_hours_text(req.hours)} deadline for game {game_id}, counted from when the proposal passes"
                if req.hours is not None
                else f"clearing game {game_id}'s deadline"
            )
            notify_players(
                int(game.id),
                f"{power_label(game_id, req.power)} proposes {what}. "
                f"Needs {needed} yes votes ({len(result['yes_votes'])}/{needed} so far). "
                "Vote with the buttons below.",
                exclude_telegram_id=_own_telegram_id(caller_user),
                buttons=[
                    [
                        {"text": "✅ Vote yes", "callback_data": f"g|{game_id}|dlv|yes"},
                        {"text": "❌ Vote no", "callback_data": f"g|{game_id}|dlv|no"},
                    ],
                    [{"text": "🎮 Game menu", "callback_data": f"g|{game_id}|hub|n"}],
                ],
                skip_out=True,
            )
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify deadline proposal for game %s", game_id)
    return result


@router.post("/games/{game_id}/deadline/vote")
def vote_deadline_proposal(
    game_id: str,
    req: DeadlineProposalVoteRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Cast (or change) this power's yes/no vote on the pending deadline
    proposal. Only the assigned user for ``power`` may vote it."""
    caller_user, _ = _authorize_power(credentials, game_id, req.power, req.telegram_id, x_bot_secret)
    game = db_service.get_game_by_game_id(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    _refuse_deadline_change_if_over(game)
    try:
        result = api_shared.vote_on_deadline_proposal(game_id, int(game.id), req.power, req.vote)
    except api_shared.DeadlineProposalError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    invalidate_cache(f"games/{game_id}")
    try:
        exclude = _own_telegram_id(caller_user)
        if result["status"] == "accepted":
            notify_players(
                int(game.id),
                f"Game {game_id}'s deadline proposal passed: deadline now "
                f"{_deadline_text(result['deadline'], game_id)}. "
                f"This deadline covers the current phase only.",
                exclude_telegram_id=exclude,
                skip_out=True,
            )
        elif result["status"] == "rejected":
            proposer = str(result["proposed_by"]).upper()
            notify_players(
                int(game.id),
                f"Game {game_id}'s deadline proposal (from {power_label(game_id, proposer)}) "
                f"was voted down; nothing changed.",
                exclude_telegram_id=exclude,
                skip_out=True,
                # The proposer reads "Your deadline proposal" (BD4).
                own=lambda powers: (
                    f"Your deadline proposal in game {game_id} was voted down; nothing changed."
                    if proposer in powers
                    else None
                ),
            )
        elif req.vote:
            needed = result["needed_for_majority"]
            notify_players(
                int(game.id),
                f"{power_label(game_id, req.power)} voted yes on game {game_id}'s deadline proposal "
                f"({len(result['yes_votes'])}/{needed} needed).",
                exclude_telegram_id=exclude,
                skip_out=True,
            )
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify deadline vote for game %s", game_id)
    return result


@router.post("/games/{game_id}/deadline/withdraw")
def withdraw_deadline_proposal(
    game_id: str,
    req: WithdrawDeadlineProposalRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Cancel the pending deadline proposal. Only its original proposer may."""
    # ``_authorize_power`` answers a missing game with 404.
    caller_user, _ = _authorize_power(credentials, game_id, req.power, req.telegram_id, x_bot_secret)
    game = db_service.get_game_by_game_id(game_id)
    _refuse_deadline_change_if_over(game)
    try:
        result = api_shared.withdraw_deadline_proposal(game_id, req.power)
    except api_shared.DeadlineProposalError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    invalidate_cache(f"games/{game_id}")
    try:
        # The earlier "Vote with the buttons below" DM still has live buttons: say it ended.
        notify_players(
            int(game.id),
            f"{power_label(game_id, req.power)} withdrew its proposal to change the deadline "
            f"of game {game_id}; nothing changed.",
            exclude_telegram_id=_own_telegram_id(caller_user),
            skip_out=True,
        )
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify deadline withdrawal for game %s", game_id)
    return result

@router.post("/games/{game_id}/deadline/schedule")
def set_deadline_schedule(
    game_id: str,
    req: DeadlineScheduleRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Set (or, with ``schedule: null``, remove) the game's weekly deadline
    schedule, e.g. ``"Mon,Wed,Fri 16:00"`` in ``timezone``.

    Any player in the game may, like setting a deadline. Setting one arms the
    current phase's deadline to the next slot at once if the game has started
    (otherwise when it fills); after that every processed turn arms the next.
    Removing it leaves the current phase's deadline as it is.
    """
    game = db_service.get_game_by_game_id(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    api_shared.refuse_if_daide(game_id)
    user = resolve_user_or_telegram(
        credentials, req.telegram_id, bot_secret=x_bot_secret
    )
    if db_service.get_player_by_game_id_and_user_id(game_id=int(game.id), user_id=int(user.id)) is None:
        raise HTTPException(status_code=403, detail="You are not a player in this game.")
    _refuse_deadline_change_if_over(game)
    schedule = None
    if req.schedule is not None:
        try:
            schedule = parse_schedule(req.schedule, req.timezone)
        except ScheduleError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    db_service.update_game_deadline_schedule(int(game.id), schedule.to_json() if schedule else None)
    deadline = api_shared.arm_scheduled_deadline(game_id, int(game.id)) if schedule else None
    invalidate_cache(f"games/{game_id}")

    try:
        if schedule is None:
            text = (
                f"Game {game_id} no longer has a weekly deadline schedule. The current "
                f"deadline stays; later phases get one only if someone sets it."
            )
        else:
            text = f"Game {game_id}'s deadlines are now {schedule.describe()}."
            if deadline is not None:
                text += f" This phase's deadline: {api_shared.format_scheduled_deadline(deadline, schedule)}."
            else:
                text += " The first deadline is set when the game fills."
        notify_players(int(game.id), text, exclude_telegram_id=getattr(user, "telegram_id", None))
        post_to_game_group(game_id, f"⏰ {text}", GroupPost.ROUTINE)
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify deadline schedule change for game %s", game_id)
    return {
        "status": "ok",
        "schedule": api_shared.schedule_view(schedule),
        "deadline": api_shared.utc_iso(deadline),
    }


@router.post("/games/{game_id}/deadline")
def set_deadline(
    game_id: str,
    req: SetDeadlineRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Set the deadline for a game.

    Uses ``update_game_deadline`` (opens and commits its own session), not a bare
    attribute assignment on the row returned by ``get_game_by_game_id`` -- that row
    is detached the moment its session-scoped ``with`` block exits, so mutating it
    afterwards is silently discarded (``DatabaseService.commit()`` is a documented
    no-op, not a real flush).
    """
    game = db_service.get_game_by_game_id(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    api_shared.refuse_if_daide(game_id)
    # Whoever the caller is -- Bearer user, or telegram_id + bot_secret -- they
    # must hold a power in this game. Until v2.7.79 (Track T) a Bearer caller
    # could omit telegram_id and set any game's deadline unchecked.
    user = resolve_user_or_telegram(
        credentials, req.telegram_id, bot_secret=x_bot_secret
    )
    member = db_service.get_player_by_game_id_and_user_id(game_id=int(game.id), user_id=int(user.id))
    if member is None:
        raise HTTPException(status_code=403, detail="You are not a player in this game.")
    _refuse_deadline_change_if_over(game)
    if req.phase_length_seconds is not None and req.phase_length_seconds < 0:
        raise HTTPException(
            status_code=400,
            detail="phase_length_seconds must be >= 0 (0 means no automatic deadline)",
        )
    if req.deadline is not None and api_shared.naive_utc(req.deadline) <= utcnow_naive():
        raise HTTPException(
            status_code=422,
            detail="That deadline has already passed. Choose a time in the future.",
        )
    if req.phase_length_seconds is not None:
        db_service.update_game_phase_length(int(game.id), req.phase_length_seconds)
    # A bare phase-length change with no explicit deadline arms one from the
    # new length immediately, so "make this game 10-minute phases" takes
    # effect now rather than waiting for someone to also pass a deadline.
    deadline = req.deadline
    if deadline is None and req.phase_length_seconds is not None:
        deadline = api_shared.next_deadline(req.phase_length_seconds)
    db_service.update_game_deadline(int(game.id), deadline)
    # Writing it clears ``reminded_deadline``: a new deadline gets its own
    # 10-minute reminder, even if the previous one for this phase already fired.
    invalidate_cache(f"games/{game_id}")

    # Everyone plays to the same clock, so everyone hears it change. Best-effort,
    # like every other notification; the write above is already committed.
    try:
        if deadline is not None:
            when = api_shared.format_scheduled_deadline(deadline, api_shared.game_schedule(game_id))
            text = (
                f"{power_label(game_id, member.power_name)} set the deadline for game {game_id} to {when} "
                f"({api_shared.time_left_text(deadline)} left). Orders in by then; the turn "
                f"is processed automatically when it passes. This deadline covers the current phase only."
            )
        else:
            if (game_service.meta(game_id) or {}).get("auto_process"):
                text = (
                    f"The deadline for game {game_id} has been removed; auto-process is on, so the turn "
                    f"is processed as soon as every power has ordered."
                )
            else:
                text = f"The deadline for game {game_id} has been removed; the turn will be processed by hand."
        notify_players(int(game.id), text, exclude_telegram_id=getattr(user, "telegram_id", None))
        post_to_game_group(game_id, f"⏰ {text}", GroupPost.ROUTINE)
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify deadline change for game %s", game_id)
    return {
        "status": "ok",
        "deadline": api_shared.utc_iso(deadline),
        "phase_length_seconds": (
            req.phase_length_seconds
            if req.phase_length_seconds is not None
            else getattr(game, "phase_length_seconds", None)
        ),
    }

@router.get("/games/{game_id}/history/{turn}", dependencies=[Depends(require_game_reader)])
def get_game_history(game_id: str, turn: str) -> Dict[str, Any]:
    """Everything known about one turn: the board it was played on, the orders
    submitted to get there, and what those orders did.

    **Turn numbering.** ``turn`` T means: the snapshot written when T *began*
    (i.e. the board immediately after T-1 was adjudicated), plus
    ``order_history[T-1]`` and ``resolution_history[T-1]`` -- the orders given
    during T-1 and their outcomes, which is what produced this board.
    ``GameRepo.save_state`` keys a turn's history entry by the phase counter
    *before* it increments, but records the following snapshot *after* -- so a
    snapshot at T and its own history entry are one apart, not the same key.
    Turn 0 is the opening position: ``GameService.create_game`` records it as the
    turn-0 snapshot, and nothing produced it, so it has no orders. A game created
    before that snapshot existed gets the same opening board
    (``GameService.opening_snapshot``) -- every game starts from it.
    """
    row = db_service.get_game_by_game_id(str(game_id))
    if row is None:
        raise HTTPException(status_code=404, detail="Game not found")
    turn_no = resolve_turn(row, turn)
    return _game_history(game_id, row, turn_no)


def _game_history(game_id: str, row: Any, turn: int) -> Dict[str, Any]:
    snapshot = db_service.get_game_snapshot_by_game_id_and_turn(game_id=int(row.id), turn=turn)
    board: Optional[Dict[str, Any]] = None
    if snapshot is not None:
        board = {
            "phase_code": snapshot.phase_code,
            "state": snapshot.state_json,
            "units": snapshot.units,
            "supply_centers": snapshot.supply_centers,
        }
    elif turn == 0:
        board = game_service.opening_snapshot()
    orders = game_service.order_history(str(game_id)).get(str(turn - 1))
    resolution = game_service.resolution_history(str(game_id)).get(str(turn - 1))
    if board is None and orders is None and resolution is None:
        raise HTTPException(status_code=404, detail="Nothing recorded for this turn.")
    return {
        "game_id": str(game_id),
        "turn": turn,
        "phase_code": board["phase_code"] if board is not None else None,
        "state": board["state"] if board is not None else None,
        "units": board["units"] if board is not None else None,
        "supply_centers": board["supply_centers"] if board is not None else None,
        "orders": orders,
        "resolution": resolution,
    }


@router.get("/games/{game_id}/resolutions", dependencies=[Depends(require_game_reader)])
def get_resolution_history(game_id: str) -> Dict[str, Any]:
    """Per-turn adjudication outcomes, ``{turn: resolution}`` -- the outcome half of
    ``GET /games/{id}/orders/history``.

    ``GET /games/{id}/last_resolution`` answers "what happened last turn" and is
    overwritten every turn; this answers it for every turn the game has played.
    Empty for turns processed before ``resolution_history`` existed. Each result is
    decorated as in ``last_resolution`` (``power``, ``order_str``, ``reason``) and each
    turn carries its ``phase`` code. Public, like ``last_resolution``: it holds only
    adjudicated, already-public outcomes.
    """
    if not game_service.exists(str(game_id)):
        raise HTTPException(status_code=404, detail="Game not found")
    return {"game_id": str(game_id), "resolutions": game_service.resolution_history_view(str(game_id))}

@router.post("/games/{game_id}/snapshot")
def save_game_snapshot(game_id: str, _: None = Depends(require_bot_or_game_member)) -> Dict[str, Any]:
    """Save a snapshot of the current game state. The bot, or the game's seated
    players and creator (CC1: any account could add unbounded rows to any game)."""
    view = game_service.view(game_id)
    if view is None:
        raise HTTPException(status_code=404, detail="Game not found")
    row = db_service.get_game_by_game_id(game_id)
    turn = int(getattr(row, "current_turn", 0) or 0)
    snapshot = db_service.create_game_snapshot(
        game_id=int(row.id),
        turn=turn,
        year=view["year"],
        season=view["season"],
        phase=view["phase_type"],
        phase_code=view["phase"],
        game_state=view,
        state_json=game_service.state_json(game_id),
        # Every processed turn writes its own row: one already there is right,
        # and a turn processed between the reads above would pair turn t+1 with
        # turn t's board.
        replace=False,
    )
    return {"status": "ok", "snapshot_id": snapshot.id, "turn": turn}

@router.get("/games/{game_id}/snapshots", dependencies=[Depends(require_game_reader)])
def get_game_snapshots(game_id: str) -> Dict[str, Any]:
    """Get all snapshots for a game"""
    game = db_service.get_game_by_game_id(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    snapshots = db_service.get_game_snapshots_by_game_id(int(game.id))  # type: ignore
    # Only the columns `MapSnapshotModel` actually has. This used to read
    # `snap.year`, `snap.season` and `snap.phase`, none of which exist on the
    # model, so the route raised AttributeError into the handler below and
    # returned 500 every time it was called. The year/season are recoverable
    # from `phase_code` ("S1901M") by any client that wants them.
    result = [
        {
            "id": snap.id,
            "turn": snap.turn_number,
            "phase_code": snap.phase_code,
            "created_at": snap.created_at.isoformat() if snap.created_at else None,
        }
        for snap in snapshots
    ]
    return {"status": "ok", "snapshots": result}

@router.post("/games/{game_id}/restore/{snapshot_id}")
def restore_game_snapshot(
    game_id: str,
    snapshot_id: int,
    x_admin_token: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Restore a game's live state to a previous snapshot. **Admin only.**

    Rewinding a game discards every player's position since the snapshot, so it
    is gated on ``X-Admin-Token`` like the other moderation actions -- until
    ``v2.7.77`` (Track R) this route took no credentials at all, and nginx
    proxies ``/api/`` to the public internet. The players are told afterwards.

    Only snapshots taken after PR5 carry ``state_json`` (the raw serialized
    ``GameState``, the only shape ``state_from_dict`` can rebuild a ``Game`` from).
    Restoring an older, pre-PR5 snapshot -- which only has the view-shaped
    ``units``/``supply_centers`` -- now fails loudly with 409 instead of the old
    stub's silent no-op.
    """
    if not is_admin_token(x_admin_token):
        raise HTTPException(status_code=403, detail="Admin token required to restore a snapshot")
    row = db_service.get_game_by_game_id(game_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Game not found")
    snapshot = db_service.get_game_snapshot_by_id(snapshot_id, int(row.id))
    if not snapshot:
        raise HTTPException(status_code=404, detail="Snapshot not found")
    snapshot_state_json = getattr(snapshot, "state_json", None)
    if not snapshot_state_json:
        raise HTTPException(
            status_code=409,
            detail="Snapshot predates state_json capture and cannot be restored",
        )
    try:
        game_service.restore_snapshot(
            game_id, snapshot_state_json, snapshot.phase_code, turn=int(snapshot.turn_number)
        )
    except ValueError as e:
        raise HTTPException(status_code=500, detail=f"Corrupt snapshot: {e}") from e
    # The restore spent the discarded phase's deadline (CP4); the restored phase
    # gets the one a freshly entered phase gets, as after a processed turn.
    db_service.update_game_deadline(int(row.id), api_shared.scheduled_deadline(game_id))
    invalidate_cache(f"games/{game_id}")
    for telegram_id_val in db_service.get_player_telegram_ids(int(row.id)):
        invalidate_cache(f"users/{telegram_id_val}")  # their game lists show the phase and turn
    try:
        notify_players(
            int(row.id),
            f"Game {game_id} has been rolled back by an admin to phase {snapshot.phase_code}. "
            f"Pending orders and draw votes were cleared -- check the board and submit fresh orders.",
        )
    except Exception:  # noqa: BLE001 -- boundary: the write is committed; a notification is a side effect
        scheduler_logger.exception("Failed to notify restore for game %s", game_id)
    return {"status": "ok", "snapshot_id": snapshot_id, "phase_code": snapshot.phase_code}

def _require_power(power: str) -> str:
    """``power`` upper-cased, or a 400 naming the powers (as the messages routes do)."""
    name = power.strip().upper()
    powers = sorted(game_service.map.home_centers)
    if name not in powers:
        raise HTTPException(status_code=400, detail=f"{name} is not a power. The powers are {', '.join(powers)}.")
    return name


@router.get("/games/{game_id}/legal_orders/{power}", dependencies=[Depends(require_game_reader)])
def get_legal_orders_for_power(game_id: str, power: str) -> Dict[str, Any]:
    """Phase-aware legal order strings for every unit ``power`` controls.

    Primary legal-orders endpoint. Delegates to the pure
    ``server.legal_orders.legal_orders_for_power`` (map + state -> data), which
    enumerates movement orders in a movement phase, retreat/disband orders in
    a retreat phase (from the dislodged unit's precomputed legal retreats),
    and build/waive or disband orders in an adjustment phase.
    """
    game = game_service.load(game_id)
    if game is None:
        raise HTTPException(status_code=404, detail="Game not found")
    return legal_orders_for_power(game_service.map, game.state, _require_power(power))
