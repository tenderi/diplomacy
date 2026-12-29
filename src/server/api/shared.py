"""
Shared dependencies and utilities for API route modules.

This module provides shared instances and utilities that are used across
multiple route modules to avoid circular imports and ensure consistency.
"""
import asyncio
import hmac
import logging
import math
import os
import pytz
from datetime import datetime, timezone, timedelta
import re
from dataclasses import dataclass, field
from enum import Enum
from fastapi import HTTPException
from typing import Callable, Coroutine, Dict, Any, Iterable, Optional, TYPE_CHECKING

from ..db_config import SQLALCHEMY_DATABASE_URL
from persistence.database import utcnow_naive
from persistence.database_service import DatabaseService, DeadlineProposalChange
from persistence.game_repo import DeadlineChangedError, GameRepo, StaleGameError
from sqlalchemy.exc import SQLAlchemyError
from ..server import Server
from .error_log import audit_logger as _admin_audit_logger, current_request
from ..nickname import sender_label
from ..game_service import GameOverError, GameService
from .. import deadline_schedule
from ..response_cache import invalidate_cache
from ..telegram_bot.alerting import AdminAlertHandler, admin_telegram_id

if TYPE_CHECKING:
    from ..daide.server import DaideServer

_shared_logger = logging.getLogger(__name__)

# One stream handler, on the root logger, for every logger in the process:
# uvicorn configures only its own loggers, and a root logger with no handler at
# all prints through Python's last-resort handler -- which stops the moment any
# handler is added to the root (``install_admin_alerts`` adds one). The root
# stays at WARNING; ``diplomacy.scheduler`` is at INFO, so its INFO lines print
# as they always have. Set up before ``Server()`` below, whose logger adds a
# handler of its own only when no ancestor has one.
if not logging.getLogger().handlers:
    _stream = logging.StreamHandler()
    _stream.setFormatter(logging.Formatter('[%(asctime)s] %(levelname)s %(name)s: %(message)s'))
    logging.getLogger().addHandler(_stream)

# Shared service instances
db_service = DatabaseService(SQLALCHEMY_DATABASE_URL)
# New engine: all game state/adjudication goes through GameService (over GameRepo).
game_service = GameService(GameRepo(db_service.session_factory))
server = Server()

# The DAIDE TCP listener. None until `_api_module.py`'s lifespan starts it (or
# forever None in test contexts that never trigger lifespan / that have no DB
# configured for it to create a game against). Route modules must read this
# via `shared.daide_server` (module attribute access), never
# `from .shared import daide_server` -- the latter freezes the `None` binding
# captured at import time and never sees the later reassignment below.
daide_server: "Optional[DaideServer]" = None
# The server's event loop, recorded at startup (``_api_module``'s lifespan), so
# code running in FastAPI's worker threads -- every sync route -- can hand a
# coroutine to it (``_notify_daide_processed``).
main_loop: Optional[asyncio.AbstractEventLoop] = None

# Shared loggers
logger = logging.getLogger("diplomacy.server.api")
scheduler_logger = logging.getLogger("diplomacy.scheduler")
scheduler_logger.setLevel(logging.INFO)

# There is deliberately no NOTIFY_URL any more. Player notifications are not
# pushed at the bot; they are committed to the ``bot_outbox`` table (see
# ``notify_user`` below) and the bot pulls them over ``GET /bot/outbox``.


# How long a phase lasts when a game does not say (``games.phase_length_seconds``
# is NULL). Used only by the explicit ``POST /games/{id}/deadline`` route as the
# default for ``next_deadline`` below -- nothing arms a deadline from this
# automatically (Track N: deadlines exist only when set explicitly).
DEFAULT_PHASE_LENGTH_SECONDS = 24 * 60 * 60

# Admin token
_ADMIN_TOKEN_DEFAULT = "changeme"
ADMIN_TOKEN = os.environ.get("DIPLOMACY_ADMIN_TOKEN", _ADMIN_TOKEN_DEFAULT)
if ADMIN_TOKEN == _ADMIN_TOKEN_DEFAULT:
    _shared_logger.error(
        "SECURITY: DIPLOMACY_ADMIN_TOKEN is set to the default value 'changeme'. "
        "Set it before deploying to production."
    )
    if os.environ.get("DIPLOMACY_ENVIRONMENT") == "production":
        raise RuntimeError(
            "DIPLOMACY_ADMIN_TOKEN must be set to a strong secret in production. "
            "Refusing to start with the default value."
        )

# Bot secret: used to authenticate Telegram bot calls that use telegram_id instead of Bearer token
BOT_SECRET = os.environ.get("DIPLOMACY_BOT_SECRET", "")

# The Telegram bot's username, without the "@": the web game page builds its
# "Link a Telegram group" link (t.me/<bot>?startgroup=link_<id>) from it.
BOT_USERNAME = os.environ.get("DIPLOMACY_BOT_USERNAME", "").strip().lstrip("@") or "IronChancellorBot"

# The maintainer's Telegram chat: error alerts and player feedback are DMed here
# (through the outbox, like any notification). Unset: neither is sent.
ADMIN_TELEGRAM_ID = admin_telegram_id(os.environ.get("DIPLOMACY_ADMIN_TELEGRAM_ID"))


def install_admin_alerts() -> Optional[AdminAlertHandler]:
    """DM every error this process logs to ``ADMIN_TELEGRAM_ID`` (throttled; see
    ``telegram_bot/alerting.py``). Called once, at app import; a no-op when unset."""
    if ADMIN_TELEGRAM_ID is None:
        return None
    admin_id = ADMIN_TELEGRAM_ID
    handler = AdminAlertHandler(
        lambda text: db_service.enqueue_bot_notification(admin_id, text), source="Diplomacy API"
    )
    logging.getLogger().addHandler(handler)
    return handler


def _matches(supplied: Optional[str], expected: str) -> bool:
    """Constant-time comparison of a supplied secret; an unset one never matches."""
    if not supplied or not expected:
        return False
    return hmac.compare_digest(supplied.encode(), expected.encode())


def is_admin_token(supplied: Optional[str]) -> bool:
    """Is ``supplied`` the admin token? Every admin check goes through here, and
    every use is audited at WARNING: a proven token marks the request (the
    middleware logs the route and status once it is answered); a wrong one is
    logged now. A request with no token is not logged (dual-auth routes call
    this for callers who never meant to be admin). The token is never logged."""
    ok = _matches(supplied, ADMIN_TOKEN)
    info = current_request.get()
    where = info["where"] if info else "(no request)"
    if ok:
        if info is not None:
            info["admin"] = True
    elif supplied:
        _admin_audit_logger.warning("ADMIN TOKEN REJECTED on %s", where)
    return ok


def is_bot_secret(supplied: Optional[str]) -> bool:
    """Is ``supplied`` the bot secret? Every bot-secret check goes through here."""
    return _matches(supplied, BOT_SECRET)

# Per-game asyncio locks to prevent concurrent PROCESS_TURN calls
_process_turn_locks: Dict[str, asyncio.Lock] = {}


def get_process_turn_lock(game_id: str) -> asyncio.Lock:
    """Return (creating if needed) the per-game asyncio Lock for PROCESS_TURN."""
    if game_id not in _process_turn_locks:
        _process_turn_locks[game_id] = asyncio.Lock()
    return _process_turn_locks[game_id]




def game_buttons(game_id: Any, *, ended: bool = False, orders: bool = True) -> list[list[dict[str, str]]]:
    """Inline buttons for a notification about ``game_id``.

    The bot routes ``g|{game_id}|{action}`` callbacks to its game hub
    (``telegram_bot/hub.py``), so a player can act on a "turn processed" or
    "deadline soon" DM with one tap instead of typing a command and a game id.
    The trailing ``|n`` asks the bot to answer in a *new* message rather than
    editing this one, so the notification itself stays readable.
    """
    if ended:
        return [[{"text": "🗺 Final map", "callback_data": f"g|{game_id}|map|n"}]]
    if not orders:  # the reader has nothing to order (CL3)
        return [
            [{"text": "🗺 Map", "callback_data": f"g|{game_id}|map|n"}],
            [{"text": "🎮 Game menu", "callback_data": f"g|{game_id}|hub|n"}],
        ]
    return [
        [
            {"text": "📝 Enter orders", "callback_data": f"g|{game_id}|all|n"},
            {"text": "🗺 Map", "callback_data": f"g|{game_id}|map|n"},
        ],
        [{"text": "🎮 Game menu", "callback_data": f"g|{game_id}|hub|n"}],
    ]


def notify_user(
    telegram_id: Any, message: str, buttons: Optional[list[list[dict[str, str]]]] = None
) -> Optional[int]:
    """Queue one Telegram DM for the bot to deliver. Returns the outbox row id.

    **This is the only way server code may notify a player.** It writes the
    notification to ``bot_outbox`` -- the same Postgres the game state is in --
    and returns immediately; the bot pulls the row over
    ``GET /bot/outbox`` and acks it once Telegram has accepted the message. So a
    bot restart, a host reboot, or an API outage of any length
    *delays* the DM rather than losing it, and the bot prefixes the original
    time to anything it delivers late.

    The previous mechanism was a ``requests.post`` to a small HTTP server the
    bot ran on port 8081, ``timeout=2``, failure logged and forgotten. That was
    tolerable when both processes shared one host; it is not now that they sit
    on opposite ends of a residential uplink. It also blocked the event loop
    for up to two seconds per player from inside the deadline scheduler.

    Non-numeric ids (test fixtures like ``"u1"``) are skipped, not errored,
    exactly as before. A database failure here is logged and swallowed: the
    caller has already committed a state change, and the notification is not
    the contract (rule 3 in ``docs/specs/architecture.md``).
    """
    try:
        telegram_id_int = int(telegram_id)
    except (TypeError, ValueError):
        scheduler_logger.debug(f"Skipping notification for non-numeric telegram_id: {telegram_id}")
        return None
    try:
        row_id = db_service.enqueue_bot_notification(
            telegram_id_int, message, payload={"buttons": buttons} if buttons else None
        )
    except SQLAlchemyError:
        scheduler_logger.exception("Failed to queue notification for telegram_id %s", telegram_id)
        return None
    scheduler_logger.info(f"Queued notification #{row_id} for telegram_id {telegram_id}: {message}")
    return row_id


def notify_players(
    game_id: int,
    message: str,
    exclude_telegram_id: Optional[str] = None,
    buttons: Optional[list[list[dict[str, str]]]] = None,
    *,
    own: Optional[Callable[[list[str]], Optional[str]]] = None,
    skip_out: bool = False,
    buttons_for_own: bool = True,
) -> None:
    """Notify all players in a game, via ``notify_user`` (the durable outbox).

    ``skip_out`` leaves out a player whose every power is out of the game
    (conceded or eliminated): for a DM that asks the table to act (a draw
    vote, a deadline proposal), which such a player cannot (CD1, as BS2 does
    for the turn DM).

    ``own``, when given, is called with each recipient's powers and returns the
    text for a reader the message is about -- addressed to them as "you"
    (BD4) -- or ``None`` for the common ``message``.

    ``buttons`` (see ``game_buttons``) ride along as inline buttons on each DM,
    except a reader's ``own`` text when ``buttons_for_own`` is false (its text
    does not ask them to do what the buttons do).

    ``exclude_telegram_id`` skips one player: whoever caused the event (a draw
    vote, a concession, a deadline change, ...) and already has the outcome in
    their HTTP response. The turn-processed DM is per player and goes through
    ``notify_user`` directly (see ``notify_turn_processed``).

    **This function used to send nothing at all, ever.** It iterated
    ``PlayerModel`` rows and read ``getattr(player, 'telegram_id', None)``, but
    ``telegram_id`` is a column on ``UserModel`` (players reference a user by
    ``user_id``), so the value was unconditionally ``None``, the guard never
    passed, and every notification in the system -- turn processed, deadline
    reminder, player joined, game full, broadcast, game ended -- was dead code
    that logged nothing and raised nothing. Found while unifying the two
    ``process_turn`` fan-outs (G3): the two paths did agree, in that neither
    notified anybody. The join now lives in
    ``DatabaseService.get_player_telegram_ids`` so no caller can reintroduce it.
    """
    if own is not None:
        recipients = list(db_service.get_player_powers_by_telegram_id(game_id).items())
    else:
        recipients = [(t, []) for t in db_service.get_player_telegram_ids(game_id)]
    out: frozenset[str] = frozenset()
    if skip_out:
        if own is None:
            recipients = list(db_service.get_player_powers_by_telegram_id(game_id).items())
        out = game_service.eliminated_powers(str(game_id))
    for telegram_id_val, powers in recipients:
        if exclude_telegram_id is not None and str(telegram_id_val) == str(exclude_telegram_id):
            continue
        if skip_out and powers and all(p in out for p in powers):
            continue
        own_text = own(powers) if own is not None else None
        notify_user(telegram_id_val, own_text or message, None if own_text and not buttons_for_own else buttons)


# --- Player identity: anonymous and public games ------------------------------
#
# A game is created anonymous or public (``games.anonymous``) and stays that way.
# In an anonymous game players are known only by their power: every announcement
# and relayed message names the power alone, and no API read says who holds a
# seat -- not the name, not the Telegram id, not the numeric user id (which a
# public game's player list would map straight back to a name). In a public game
# the player's name rides along with the power everywhere it is announced.


def is_anonymous(game_id: Any) -> bool:
    """Whether ``game_id`` (the public id or the numeric primary key) is an
    anonymous game. An unknown game reads as public."""
    meta = game_service.meta(str(game_id))
    return bool(meta and meta.get("anonymous"))


def power_label(game_id: Any, power: str, user: Any = None) -> str:
    """How an announcement names ``power``: ``FRANCE`` in an anonymous game,
    ``FRANCE (Alice)`` in a public one.

    ``user`` is the player to name, for a caller that already has them -- or
    whose seat was just vacated, so a lookup would find nobody. Without it the
    seat's current holder is named. A seat nobody holds, or a player with no
    nickname, is the power alone.
    """
    power = power.upper()
    if is_anonymous(game_id):
        return power
    if user is None:
        seat = db_service.get_player_by_game_id_and_power(game_id=game_id, power=power)
        user_id = getattr(seat, "user_id", None) if seat is not None else None
        user = db_service.get_user_by_id(int(user_id)) if user_id is not None else None
    return sender_label(power, user)


def player_rows(game: Any) -> list[dict[str, Any]]:
    """A game's seats as API clients see them (``GET /games/{id}/players``, the
    group dashboard): ``power``, ``seated``, ``is_active``, ``out`` and, in a public
    game only, ``user_id``/``nickname`` (``None`` when anonymous). Never a Telegram id:
    the route is public, and that id names a real Telegram account. ``out`` is true
    for a power that conceded or was eliminated (``GameService.eliminated_powers``,
    as ``orders_status`` and ``draw_vote_status`` use it); the seat keeps ``seated``.
    ``eliminated`` is the same test but kept once the game has ended (``out`` is then false,
    so the losers can still talk), for the "Out" marker."""
    out = game_service.eliminated_powers(str(game.game_id))
    out_at_end = game_service.out_powers(str(game.game_id))
    anonymous = bool(getattr(game, "anonymous", False))
    rows: list[dict[str, Any]] = []
    for p in db_service.get_players_by_game_id(int(game.id)):
        user = db_service.get_user_by_id(int(p.user_id)) if p.user_id is not None and not anonymous else None
        rows.append({
            "power": p.power_name,
            "seated": p.user_id is not None,
            "user_id": None if anonymous else p.user_id,
            "is_active": getattr(p, "is_active", True),
            "out": str(p.power_name).upper() in out,
            "eliminated": str(p.power_name).upper() in out_at_end,
            "nickname": getattr(user, "nickname", None) if user is not None else None,
        })
    return rows


def invalidate_user_caches(user_id: int, *telegram_ids: Optional[str]) -> None:
    """Drop what a change to one account (its nickname, its Telegram link) leaves stale:
    ``GET /users/{telegram_id}/games`` for each of ``telegram_ids`` (the account's old and
    new id) and ``GET /games/{id}/players`` -- which shows the nickname -- for every game
    the account is seated in."""
    for telegram_id in telegram_ids:
        if telegram_id:
            invalidate_cache(f"users/{telegram_id}")
    for player in db_service.get_players_by_user_id(int(user_id)):
        game = db_service.get_game_by_id(int(player.game_id))
        if game is not None:
            invalidate_cache(f"games/{game.game_id}")


def _notify_daide_processed(game_id: str, resolved_phase: Optional[str]) -> None:
    """Tell the DAIDE sessions on ``game_id`` a turn was processed
    (`DaideServer.notify_game_processed`: `NOW`/`ORD`/`OUT`/`SLO`).

    The turn's resolution is read here, synchronously: the coroutine may run
    only after ``after_turn_processed`` has processed the empty phase after it
    (BV2), whose resolution would then be the stored ``last_resolution`` and be
    sent as this turn's `ORD`s."""
    if daide_server is None:
        return
    resolution = game_service.last_resolution(game_id) if resolved_phase is not None else None
    _run_on_daide_loop(
        game_id,
        lambda daide: daide.notify_game_processed(game_id, resolved_phase=resolved_phase, resolution=resolution),
    )


def _notify_daide_drawn(game_id: str) -> None:
    """Tell the DAIDE sessions on ``game_id`` the game ended in a draw
    (`DaideServer.broadcast_draw_completion`: `DRW`), whichever surface cast the
    deciding vote (BD10). The broadcast is idempotent per game, so a draw that a
    DAIDE vote completed -- which `DaideServer.draw_voted` broadcasts itself --
    still sends `DRW` once."""
    _run_on_daide_loop(game_id, lambda daide: daide.broadcast_draw_completion(game_id))


def _run_on_daide_loop(
    game_id: str, make_coro: "Callable[[DaideServer], Coroutine[Any, Any, None]]"
) -> None:
    """Bridge an async `DaideServer` broadcast into whatever context a
    *synchronous* call site (`process_due_deadlines`, run on a worker thread by
    the scheduler; a sync route; a test) happens to run in. No-op when no DAIDE
    listener is up (`daide_server` is `None` in most test contexts and whenever
    the listener failed to bind).

    With a running loop it schedules a task (doesn't block the loop); on a worker
    thread it hands the coroutine to ``main_loop``, which owns the DAIDE
    connections; with no loop at all (a script, a sync test) it runs it to
    completion via `asyncio.run`.
    """
    if daide_server is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        loop.create_task(make_coro(daide_server))
        return
    # A sync route (W10's auto-processing runs from POST /games/set_orders) is on
    # a worker thread: the DAIDE connections belong to the main loop, so the
    # coroutine must run there, not in a fresh loop of this thread's own.
    if main_loop is not None and main_loop.is_running():
        asyncio.run_coroutine_threadsafe(make_coro(daide_server), main_loop)
        return
    try:
        asyncio.run(make_coro(daide_server))
    except RuntimeError:
        scheduler_logger.debug("DAIDE notify skipped for %s: no event loop available here", game_id)


class GroupPost(Enum):
    """How much a group announcement matters, checked against the group's
    ``notification_level`` setting. Every call site of ``post_to_game_group``
    declares one.

    ``ROUTINE`` goes out only at level ``all`` (joins, takeovers, deadline notices,
    reminders, stuck-phase notices); ``IMPORTANT`` also at ``important`` (turn
    processed, game endings, eliminations, concessions); ``PLAYER_SENT`` at every
    level (a player asked for it to be posted).
    """

    ROUTINE = "routine"
    IMPORTANT = "important"
    PLAYER_SENT = "player_sent"


def level_allows(settings: Dict[str, Any], kind: GroupPost) -> bool:
    """Whether a group whose settings are ``settings`` takes a post of ``kind``."""
    level = settings.get("notification_level", "all")
    if kind is GroupPost.PLAYER_SENT or level not in ("important", "none"):
        return True
    return level == "important" and kind is GroupPost.IMPORTANT


def post_to_game_group(game_id: Any, text: str, kind: GroupPost, *, dm_start: Optional[str] = None) -> None:
    """Queue an announcement for the Telegram group linked to ``game_id``, if any,
    its ``auto_post_notifications`` setting is on and its ``notification_level``
    lets a post of this ``kind`` through. Best-effort, like every notification.

    ``dm_start`` adds a button that opens a *private* chat with the bot
    (``https://t.me/<bot>?start=<dm_start>``; the bot fills in its own name). A group must never get order buttons: whatever is pressed
    there, everyone in the group sees.
    """
    try:
        info = db_service.get_game_channel_info(str(game_id))
        settings = (info or {}).get("settings") or {}
        if not info or not settings.get("auto_post_notifications", True) or not level_allows(settings, kind):
            return
        db_service.enqueue_bot_notification(
            info["channel_id"], text, kind="channel_text", payload={"dm_start": dm_start} if dm_start else None
        )
    except SQLAlchemyError as e:
        scheduler_logger.warning(f"Could not queue a group announcement for game {game_id}: {e}")


_SEASON_NAMES = {"S": "Spring", "F": "Fall", "W": "Winter"}
_PHASE_NAMES = {"M": "movement", "R": "retreats", "A": "adjustments"}


def phase_label(phase_code: str) -> str:
    """``"S1901M"`` -> ``"Spring 1901 movement"``; anything else is returned as is."""
    season, year, kind = phase_code[:1], phase_code[1:-1], phase_code[-1:]
    if season in _SEASON_NAMES and kind in _PHASE_NAMES and year.isdigit():
        return f"{_SEASON_NAMES[season]} {year} {_PHASE_NAMES[kind]}"
    return phase_code


def _post_turn_to_channel(
    game_id: str,
    message: str,
    processed_turn: Optional[int] = None,
    processed_phase: Optional[str] = None,
    result_turn: Optional[int] = None,
    game_ended: bool = False,
) -> None:
    """Queue a turn-start notification and a fresh map for a linked channel.

    ``result_turn`` is the last turn processed when phases nobody had to order
    were folded in after ``processed_turn`` (BV2, ``FoldCarry``): the orders map
    is still ``processed_turn``'s, the one the players ordered, and the result
    map is the board after ``result_turn``. Unset, both are ``processed_turn``'s.

    Best-effort by design: a Telegram outage must never fail a turn that is
    already committed to Postgres. A cheap no-op for the common case (no
    linked channel).

    **Queued, not sent.** This used to call straight into
    ``telegram_bot.channels``, which only has a live ``Bot`` instance inside
    the bot's own process -- the API and the bot are separate containers, so
    every one of those calls silently did nothing (no exception; the module's
    own ``if not _telegram_bot: return None`` guard ate it). ``POST
    /games/{id}/channel``'s confirmation text has promised "maps will be
    posted after each turn" since that route existed; it never once happened.
    Routed through ``bot_outbox`` instead -- the same durable, polled queue
    every player DM already uses (``notify_user`` above) -- so this actually
    reaches Telegram, and survives an API or bot restart mid-delivery. The
    bot resolves ``channel_map``'s ``payload.game_id`` back into image bytes
    itself via ``GET /games/{id}/map`` (see ``telegram_bot/notifications.py``);
    nothing renders a map file on this side or expects the bot to read one off
    a filesystem the two containers don't share.
    """
    try:
        channel_info = db_service.get_game_channel_info(game_id)
        if not channel_info:
            return
        channel_id = channel_info.get("channel_id")
        settings = channel_info.get("settings") or {}
        if not level_allows(settings, GroupPost.IMPORTANT):
            return  # notification_level "none" silences the maps along with the text

        if settings.get("auto_post_notifications", True):
            # A game that just ended has nothing left to order: no orders button.
            db_service.enqueue_bot_notification(
                channel_id,
                f"🏆 Game {game_id} has ended\n{message}" if game_ended else f"🔔 Turn Processed - Game {game_id}\n{message}",
                kind="channel_text",
                # Orders are sent in private; this button opens that chat.
                payload=None if game_ended else {"dm_start": f"orders_{game_id}"},
            )

        if settings.get("auto_post_maps", True) and processed_turn is not None:
            # Two images per processed turn: the orders on the board they were given
            # on, and the board they produced. Each is fetched by turn number, not
            # "the current map", so a post the bot delivers late -- it was down, or
            # the next turn ran first -- still shows the turn it announces.
            # A fold (BV2) shows the board after the folded phases, still captioned with
            # the phase the players ordered: the folded ones had nothing to order.
            last_turn = processed_turn if result_turn is None else result_turn
            label = phase_label(processed_phase) if processed_phase else f"turn {processed_turn}"
            if game_service.resolution_history(game_id).get(str(processed_turn), {}).get("results"):
                db_service.enqueue_bot_notification(
                    channel_id,
                    f"📝 Game {game_id} · {label}: orders and results",
                    kind="channel_map",
                    payload={"game_id": game_id, "path": f"/games/{game_id}/map/turn/{processed_turn}/orders"},
                )
            db_service.enqueue_bot_notification(
                channel_id,
                f"🗺️ Game {game_id} · {label}: the result",
                kind="channel_map",
                payload={"game_id": game_id, "path": f"/games/{game_id}/map/history/{last_turn + 1}"},
            )
    except Exception:  # noqa: BLE001 -- boundary: a post-commit side effect must not fail the turn
        scheduler_logger.exception("Channel integration check failed for game %s", game_id)


def _join_names(names: list[str]) -> str:
    """``A``, ``A and B``, ``A, B and C``."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def notify_game_drawn(
    game_id: str,
    numeric_game_id: int,
    winners: list[str],
    *,
    cause: Optional[str] = None,
    exclude_telegram_id: Optional[str] = None,
) -> None:
    """Announce a game that just ended in an agreed draw, naming who shares it.
    ``cause`` is the write that completed the quorum when it was not a vote
    ("FRANCE has conceded", BZ1); it leads the sentence.

    A draw is not a processed turn: ``GameService.submit_draw_vote`` ends the game
    inline when the last vote reaches quorum. So this is not
    ``notify_turn_processed``, whose group post is headed "Turn Processed" and
    carries the turn's maps -- both wrong here. Every player but the deciding voter
    (who has the result in their response) gets the DM; the group gets the same
    sentence. Best-effort, like every notification: the draw is already committed.
    """
    def drawn(sharers: list[str], you: bool = False) -> str:
        names = (["you"] if you else []) + [power_label(game_id, power) for power in sharers]
        ended = f"{cause}, and game {game_id} has ended" if cause else f"Game {game_id} has ended"
        return f"{ended} in a draw" + (f" shared by {_join_names(names)}" if names else "") + "."

    def own(powers: list[str]) -> Optional[str]:
        # A sharer reads "shared by you, ENGLAND and ITALY" (BD4).
        if not set(powers) & set(winners):
            return None
        return drawn([p for p in winners if p not in powers], you=True)

    text = drawn(list(winners))
    try:
        notify_players(
            numeric_game_id,
            text,
            exclude_telegram_id=exclude_telegram_id,
            buttons=game_buttons(game_id, ended=True),
            own=own,
        )
    except (SQLAlchemyError, OSError) as e:
        scheduler_logger.error(f"Failed to notify players of the draw in game {game_id}: {e}")
    post_to_game_group(game_id, f"🤝 Draw - Game {game_id}\n{text}", GroupPost.IMPORTANT)


def _settle_ended_game(game_id: str, numeric_game_id: int) -> None:
    """What every game ended without a processed turn needs (a draw, a
    concession or a dummy that left nobody to play): its cached views and each
    player's cached game list, which shows its status, are dropped, and its
    deadline is cleared -- there will never be another turn. Best-effort."""
    invalidate_cache(f"games/{game_id}")
    try:
        for telegram_id_val in db_service.get_player_telegram_ids(numeric_game_id):
            invalidate_cache(f"users/{telegram_id_val}")
        db_service.update_game_deadline(numeric_game_id, None)
    except SQLAlchemyError as e:
        scheduler_logger.error(f"Failed to settle ended game {game_id}: {e}")


def announce_draw(
    game_id: str,
    numeric_game_id: int,
    winners: list[str],
    *,
    cause: Optional[str] = None,
    exclude_telegram_id: Optional[str] = None,
) -> None:
    """Everything a game that just ended in an agreed draw announces, whichever
    write completed the quorum (a vote, a concession, a dummy toggle; BZ1): the
    DAIDE sessions get `DRW` (BD10), the caches and the deadline are settled,
    and the players and the group are told (``notify_game_drawn``)."""
    _notify_daide_drawn(game_id)
    _settle_ended_game(game_id, numeric_game_id)
    notify_game_drawn(
        game_id, numeric_game_id, winners, cause=cause, exclude_telegram_id=exclude_telegram_id
    )


def after_draw_ended(game_id: str, winners: list[str]) -> None:
    """A draw that no vote completed (a released DAIDE power left a quorum whose
    votes were all in, EK4): settled and announced as a voted one
    (``announce_draw``: DAIDE `DRW`, caches, deadline, players, group).
    Best-effort, like every notification: the draw is already committed."""
    invalidate_cache(f"games/{game_id}")
    try:
        row = db_service.get_game_by_game_id(game_id)
    except SQLAlchemyError as e:
        scheduler_logger.error(f"Failed to announce the draw in game {game_id}: {e}")
        return
    if row is None:
        _notify_daide_drawn(game_id)
        return
    announce_draw(game_id, int(row.id), winners)


def after_draw_vote(
    game_id: str,
    power: str,
    vote: bool,
    result: dict[str, Any],
    *,
    exclude_telegram_id: Optional[str] = None,
) -> None:
    """Everything that follows a recorded draw vote, whichever surface cast it.

    ``result`` is what ``GameService.submit_draw_vote`` returned. The HTTP route
    (``POST /games/{id}/draw_vote``) and the DAIDE listener (``DRW`` /
    ``NOT (DRW)``, through the ``on_draw_vote`` hook ``_api_module`` gives
    ``DaideServer``) both call this, so a vote notifies the same people
    whichever way it arrives (BD8); a completed draw also reaches the DAIDE
    sessions as `DRW` (BD10). ``exclude_telegram_id`` is the voter, who
    has the outcome in their own response; a DAIDE voter has no Telegram id.

    `submit_draw_vote` finalizes the game inline the moment quorum is reached and
    returns the outcome only to the power that cast the deciding vote -- and
    because the game is then COMPLETED, the deadline scheduler skips it
    (`get_games_with_deadlines_and_active_status`), so no later turn-processed
    fan-out covers for it (G3a). Best-effort, like every other notification: a
    Telegram outage must not fail a draw already committed to Postgres.
    """
    invalidate_cache(f"games/{game_id}")
    try:
        row = db_service.get_game_by_game_id(game_id)
        if row is None:
            if result.get("quorum_reached"):
                _notify_daide_drawn(game_id)
            return
        if result.get("quorum_reached"):
            # A draw ends the game inline, without a turn being processed --
            # there will never be another one, so its deadline is cleared
            # rather than left displayed by /status.
            announce_draw(
                game_id,
                int(row.id),
                list(result.get("winners") or []),
                exclude_telegram_id=exclude_telegram_id,
            )
        elif result.get("changed"):
            # A vote that does *not* end the game is still worth announcing:
            # otherwise a player only discovers a draw is being negotiated by
            # running /status, and a draw is the one outcome every power has a
            # veto over. A withdrawal goes to the same people, or they keep
            # believing the count they were last told. A repeated yes, or a
            # withdrawal with no vote to withdraw, changed nothing: no notice.
            # Both fields are always lists from `GameService.submit_draw_vote`:
            # `votes` is the yes-voters, `required` every power that must agree.
            tally = f"({len(result.get('votes') or [])}/{len(result.get('required') or [])} agreed)"
            vacant = result.get("vacant")
            if vacant is None:  # the DAIDE hook passes the service's result as is
                vacant = vacant_voters(
                    game_id,
                    int(row.id),
                    set(result.get("required") or ()) - set(result.get("votes") or ()),
                )
            label = power_label(game_id, power)
            text = (
                f"{label} has voted to end game {game_id} in a draw {tally}. "
                "Draw votes last until this phase is processed."
                if vote
                else f"{label} has withdrawn its vote to end game {game_id} in a draw {tally}."
            )
            tail = " " + vacant_seat_hint(game_id, vacant) if vacant else ""
            own = None
            if vote:
                # The line says what the reader can do: agree, or, having voted already,
                # withdraw (DV1). It goes before the vacant-seat hint, as it always did.
                yes = set(result.get("votes") or ())
                agree = f"{text} Use /draw {game_id} to agree.{tail}"
                voted = f"{text} You have already voted. Use /nodraw {game_id} to withdraw.{tail}"
                text = agree

                def own(powers: list[str]) -> Optional[str]:
                    return voted if any(p in yes for p in powers) else None

            else:
                text += tail
            # The phase rides in the callback so an old DM cannot vote in a later phase.
            phase = result.get("phase")
            agree_button = (
                [[{"text": "🕊️ Agree to draw", "callback_data": f"g|{game_id}|dr|{phase}|n"}]]
                if vote and phase
                else None
            )
            notify_players(
                int(row.id), text, exclude_telegram_id=exclude_telegram_id, own=own, skip_out=True,
                buttons=agree_button, buttons_for_own=False,
            )
    except (SQLAlchemyError, OSError) as e:
        scheduler_logger.error(f"Failed to notify draw vote for game {game_id}: {e}")


def _turn_ending_texts(game_id: str, winners: list[str], how: str) -> tuple[str, str]:
    """(everyone's line, the sole winner's own line) for a game a turn ended,
    both without the final full stop."""
    ended = f"Game {game_id} has ended"
    if how == "solo":
        return f"{ended}: {power_label(game_id, winners[0])} has won with a solo victory", (
            f"{ended}: you have won with a solo victory."
        )
    if how == "last_standing":
        return f"{ended}: {power_label(game_id, winners[0])} is the last power standing and wins", (
            f"{ended}: you are the last power standing and win."
        )
    if how == "no_winner":
        return f"{ended}: no power is left, so nobody wins", ""
    if how == "only_dummies":
        return f"{ended}: only civil-disorder powers are left, so nobody wins", ""
    return ended, ""


@dataclass
class FoldCarry:
    """What a folded call of ``notify_turn_processed`` (BV2) leaves for the next
    one, which notifies for the whole chain: each player's DM lines, keyed by
    Telegram id, and the group post the folded call held back -- its news lines,
    the turn (and phase) whose orders map the group gets, the one the players
    ordered, and the last turn processed, whose result map it gets. ``message``
    is the group text the folded call would have posted itself, for
    ``send_carried`` when no later call will post."""

    dms: dict[str, list[str]] = field(default_factory=dict)
    group: list[str] = field(default_factory=list)
    turn: Optional[int] = None
    phase: Optional[str] = None
    last_turn: Optional[int] = None
    message: str = ""

    @property
    def started(self) -> bool:
        """Whether a folded call has filled this in."""
        return self.last_turn is not None


def notify_turn_processed(
    game_id: str,
    numeric_game_id: int,
    *,
    trigger: str,
    game_ended: bool = False,
    exclude_telegram_id: Optional[str] = None,
    processed_turn: Optional[int] = None,
    processed_phase: Optional[str] = None,
    next_deadline_text: Optional[str] = None,
    deadline_cleared: bool = False,
    fold: bool = False,
    carried: Optional[FoldCarry] = None,
    caller_lines: Optional[list[str]] = None,
) -> FoldCarry:
    """The single fan-out for "a turn was processed". Used by **both** trigger paths.

    ``fold`` means the new phase needs nobody and is about to be processed too
    (BV2, ``after_turn_processed``): no player DM goes out for it. What each
    player's DM would have said about the turn just processed -- its results,
    a trapped unit's disband notice, units removed -- is returned instead,
    keyed by Telegram id, and the next call takes it as ``carried`` and puts it
    in that player's DM, after the line naming the phase that needs them. The
    group post is held back the same way (#414): the last call posts once for
    the whole chain -- one text naming the phase that needs orders, carrying the
    folded phases' news (a trapped unit's disband among it), then the orders map
    of the turn the players ordered and the board after the last folded phase.
    Returns an empty ``FoldCarry`` unless ``fold``.

    ``next_deadline_text`` names the new phase's deadline when the game's weekly
    schedule armed one, and is appended to the DM and the channel post.
    ``deadline_cleared`` means the phase just processed had a deadline and the new
    one has none (BE1): both messages then say "No deadline is set for <phase>."

    ``processed_turn``/``processed_phase`` name the turn just adjudicated; with them
    the game's Telegram group also gets that turn's orders map and result map.
    ``game_ended`` means the turn ended the game (a solo victory, or one power or
    none left standing);
    a draw ends one without a turn and goes through ``notify_game_drawn``.

    Before this existed the two paths told players wildly different amounts (G3):
    the deadline path DM'd every player, reset the reminder flag and posted a
    notification plus a rendered map to the linked channel, while the manual
    route notified *nobody* unless the game had just ended. So the failure case
    was richly instrumented and the success case was silent. Both now call here,
    so they cannot drift again.

    ``trigger`` is ``"deadline"`` or ``"manual"`` and changes only the *wording*
    of the player DM -- a missed deadline is worth saying out loud, since a
    player who is used to being asked may not have submitted. Which surfaces get
    notified is deliberately identical either way; see the notification matrix in
    ``docs/specs/architecture.md``.

    The DM is per player and names the new phase (``turn_message``): in a
    retreat or adjustment phase only the powers ``GameService.phase_duties``
    lists owe orders, and they are told their dislodged units' retreat options
    or their build/disband count; everyone else is told to wait. The caller is
    excluded except when they owe orders in such a phase -- their HTTP response
    carries the resolution, not those options.

    Synchronous on purpose, so the sync scheduler path and the ``async`` route
    can share it unchanged. Since notifications became outbox inserts
    (``notify_user``) that costs one short database write per player rather
    than the two-second HTTP timeout it used to risk. Every send is
    best-effort and logged.
    """
    due = f" Next deadline: {next_deadline_text}." if next_deadline_text and not game_ended else ""
    group_due = due  # what the channel post ends with
    carried = carried or FoldCarry()

    ending_sentence = ""  # the ending's line for everyone (no full stop)
    own_ending = ""  # the sole winner's own line
    winners: list[str] = []
    if game_ended:
        # An empty phase that ended the game (its disbands left one power or
        # none): what the turn before it did still reaches its players.
        send_carried(game_id, carried, group=False)
        # A processed turn ends a game by a solo victory, or by leaving one
        # power standing or none (BL6, ``GameService.ending``); a draw ends it
        # without a turn and is announced by ``notify_game_drawn``. The turn's
        # own results go out first, then the ending (CM1).
        ending = game_service.ending(game_id) or {"winners": [], "how": ""}
        ending_sentence, own_ending = _turn_ending_texts(game_id, ending["winners"], ending["how"])
        winners = ending["winners"]
        fold = False

    duties_view = game_service.phase_duties(game_id) or {"phase": "", "phase_type": "MOVEMENT", "duties": {}}
    label = phase_label(duties_view["phase"])
    if game_ended:
        duties_view = {"phase": duties_view["phase"], "phase_type": "MOVEMENT", "duties": {}}
    elif deadline_cleared and not next_deadline_text:
        # /deadline is refused in a group chat, so the group is pointed at the game menu.
        group_due = (
            f"\n\nNo deadline is set for {label}. "
            f"A player can set one from the game menu in a private chat with the bot (/game {game_id})."
        )
        due = (
            f"\n\nNo deadline is set for {label}. "
            f"To set one, use /deadline {game_id} <hours> (or /deadline {game_id} schedule ...)."
        )
    phase_type = duties_view["phase_type"]
    duties: dict[str, dict[str, Any]] = duties_view["duties"]
    # The new phase has no deadline: the DM must not say orders are "due" at a time that
    # does not exist. Where the message already says so in full, it is not said twice.
    no_deadline: Optional[str] = None
    # The "To set one, use /deadline" paragraph goes to the game's creator alone (EW4):
    # anyone can propose a deadline, but seven identical nags every phase are noise.
    # Everyone else is told in one short sentence that the new phase has none.
    # A creator who is not seated on Telegram (a game made on the web, imported, or from the
    # CLI) leaves no one to single out, so every player keeps getting it.
    nag_telegram_id: Optional[str] = None
    nag_everyone = True
    if not next_deadline_text:
        current = db_service.get_game_by_game_id(game_id)
        if current is not None and current.deadline is None:
            no_deadline = "" if deadline_cleared else " No deadline is set."
    if deadline_cleared and not next_deadline_text and not game_ended:
        creator_id = (game_service.meta(game_id) or {}).get("created_by_user_id")
        creator = db_service.get_user_by_id(int(creator_id)) if creator_id is not None else None
        seated = {str(t) for t in db_service.get_player_powers_by_telegram_id(numeric_game_id)}
        if creator is not None and creator.telegram_id and str(creator.telegram_id) in seated:
            nag_everyone = False
            nag_telegram_id = str(creator.telegram_id)
    # Units that held because a vacant seat's power ordered nothing (BL5).
    vacant_line = ""
    unordered_line = ""  # the group's full list; each DM leaves out its reader's own powers (CL2)
    if processed_phase and processed_phase.endswith("M"):
        try:
            vacant_line = vacant_held_line(game_id, numeric_game_id, processed_turn)
        except SQLAlchemyError as e:
            scheduler_logger.error(f"Failed to read the vacant seats of game {game_id}: {e}")
        if trigger == "deadline":
            try:
                unordered_line = unordered_held_line(game_id, numeric_game_id, processed_turn)
            except SQLAlchemyError as e:
                scheduler_logger.error(f"Failed to read who had not ordered in game {game_id}: {e}")
    # Dislodged units with no retreat, of powers that owe nothing (BJ2).
    forced: dict[str, list[str]] = duties_view.get("forced_disbands") or {}
    # Builds owed to a power with no free home centre: waived, told in this phase's DM (CA2).
    unbuildable: dict[str, int] = duties_view.get("waived_builds") or {}
    because = " because its deadline passed." if trigger == "deadline" else "."
    header = f"The turn has been processed for game {game_id}" + because
    # Units the adjustment just processed removed for a power that ordered too
    # few disbands (BD5): told to that power's player and to the group.
    # And units a retreat phase removed though their power never disbanded them
    # (BJ1): a retreat that bounced, or a unit left without a retreat order.
    disorder: dict[str, list[str]] = {}
    lost: dict[str, list[str]] = {}
    waived: dict[str, tuple[int, bool]] = {}
    chosen: dict[str, int] = {}
    try:
        if processed_turn is not None:
            chosen = game_service.chosen_waives(game_id, processed_turn)
            waived = game_service.waived_builds(game_id, processed_turn)
            disorder = game_service.civil_disorder_disbands(game_id, processed_turn)
            lost = game_service.retreat_disbands(game_id, processed_turn)
    except SQLAlchemyError as e:
        scheduler_logger.error(f"Failed to read civil-disorder disbands for game {game_id}: {e}")
    # What the turn did to each power's own units, and its centre changes (BW1):
    # told only to that power's player, never to the group.
    outcomes: dict[str, list[str]] = {}
    try:
        if processed_turn is not None:
            outcomes = game_service.turn_outcomes(game_id, processed_turn)
    except SQLAlchemyError as e:
        scheduler_logger.error(f"Failed to read the turn outcomes of game {game_id}: {e}")
    processed_label = phase_label(processed_phase) if processed_phase else "the last turn"
    # Powers this turn eliminated (BS2): the table is told once, here; a power out
    # earlier (conquered or conceded) is owed no more turn DMs.
    # A failed read degrades to "no one is out", never to losing the turn's DMs.
    eliminated: frozenset[str] = frozenset()
    newly: list[str] = []
    try:
        eliminated = game_service.eliminated_powers(game_id)
        if processed_turn is not None:
            newly = game_service.eliminated_in_turn(game_id, processed_turn)
    except SQLAlchemyError as e:
        scheduler_logger.error(f"Failed to read the eliminations of game {game_id}: {e}")
    folded = FoldCarry()
    try:
        for telegram_id, powers in db_service.get_player_powers_by_telegram_id(numeric_game_id).items():
            earlier = carried.dms.get(str(telegram_id), [])
            live = [p for p in powers if p not in eliminated]
            mine = [p for p in live if p in duties]
            out_lines = [
                (
                    f"Your power {p} has been eliminated from game {game_id}: it has no units or supply centres left."
                    if p in powers
                    else elimination_line(game_id, p)
                )
                for p in newly
            ]
            removed = {p: disorder[p] for p in sorted(powers) if p in disorder}
            retreat_lost = {p: lost[p] for p in sorted(powers) if p in lost}
            trapped = {p: forced[p] for p in sorted(powers) if p in forced}
            my_waived = {p: waived[p] for p in sorted(powers) if p in waived}
            my_vacant_line = vacant_line
            if unordered_line:
                mine_line = unordered_held_line(game_id, numeric_game_id, processed_turn, leave_out=powers)
                my_vacant_line = "\n".join(x for x in (vacant_line, mine_line) if x)
            my_unbuildable = {p: unbuildable[p] for p in sorted(live) if p in unbuildable}
            # Automatic losses (civil disorder, a retreat that bounced or had no order) join
            # the power's own results block, so they carry its header too (CA3).
            block = {p: list(outcomes[p]) for p in sorted(live) if p in outcomes}
            for p, units in removed.items():
                block.setdefault(p, []).append(civil_disorder_line("You were", units))
            for p, lines in retreat_lost.items():
                block.setdefault(p, []).extend(lines)
            for p in sorted(live):
                if p in chosen:  # a build the power waived itself (CL1)
                    block.setdefault(p, []).append(chosen_waive_line(chosen[p]))
            results_lines = turn_results_lines(processed_label, dict(sorted(block.items())))
            # The caller already has the resolution in their HTTP response -- but
            # not their dislodged units' retreat options or their build count, so
            # in a retreat or adjustment phase they are told too when they owe
            # orders. In a movement phase their own client is already asking.
            # Nor does the response point out which units civil disorder or a bounced
            # retreat removed.
            if (
                exclude_telegram_id is not None
                and str(telegram_id) == str(exclude_telegram_id)
                and (phase_type == "MOVEMENT" or not mine)
                and not removed
                and not retreat_lost
                and not trapped
                and not my_unbuildable
                and not my_waived
                and not out_lines
                and not earlier
            ):
                # Left out of the DM, so the lines it would have carried go back to the
                # route, which puts them in the caller's own response.
                if caller_lines is not None:
                    caller_lines.extend(results_lines)
                continue
            if not live and not game_ended and not (removed or retreat_lost or trapped or my_waived or out_lines or earlier):
                continue  # every power this player holds is out: nothing to order, nothing new
            if fold:
                # Nothing is due from anyone in this phase (BV2): the lines go
                # into the DM for the phase after it.
                news = (
                    earlier
                    + results_lines
                    + trapped_lines(trapped, tagged=len(trapped) > 1)
                    + unbuildable_lines(my_unbuildable, tagged=len(my_unbuildable) > 1)
                    + _turn_news_lines(my_waived)
                    + out_lines
                    + ([my_vacant_line] if my_vacant_line else [])
                )
                if news:
                    folded.dms[str(telegram_id)] = news
                continue
            if game_ended:
                sole = own_ending if len(winners) == 1 and winners[0] in powers else ""
                body = "\n".join(
                    [header, *earlier, *results_lines, *_turn_news_lines(my_waived), *out_lines]
                    + ([my_vacant_line] if my_vacant_line else [])
                    + [sole or f"{ending_sentence}."]
                )
                notify_user(telegram_id, body, game_buttons(game_id, ended=True))
                continue
            body = (
                "\n".join(
                    ([turn_message(header, label, phase_type, {p: duties[p] for p in mine}, trapped, my_unbuildable, no_deadline)] if live else [header])
                    + earlier
                    + results_lines
                    + _turn_news_lines(my_waived)
                    + out_lines
                )
                + (f"\n{my_vacant_line}" if my_vacant_line else "")
            )
            # A deadline closes a one-line DM; after several lines it gets its own.
            if deadline_cleared and not next_deadline_text and not nag_everyone and str(telegram_id) != nag_telegram_id:
                body += f"\n\nNo deadline is set for {label}."
                notify_user(telegram_id, body, game_buttons(game_id, orders=bool(mine)))
                continue
            notify_user(telegram_id, _close_with_due(body, due), game_buttons(game_id, orders=bool(mine)))
    except Exception:  # noqa: BLE001 -- boundary: the turn is committed; a notification is not the contract
        scheduler_logger.exception("Failed to notify players for game %s", game_id)

    processed = "The turn has been processed" + because
    owed = ", ".join(power_label(game_id, p) for p in sorted(duties))
    if game_ended:
        channel_text = processed
    elif phase_type == "MOVEMENT":
        if no_deadline is not None:
            channel_text = f"{processed} {label}: send your new orders to me in private.{no_deadline}"
        else:
            channel_text = f"{processed} {label}: new orders are due -- send them to me in private."
    elif duties:
        if no_deadline is not None:
            channel_text = (
                f"{processed} {label}: orders are needed from {owed}"
                f" -- send them to me in private.{no_deadline}"
            )
        else:
            channel_text = (
                f"{processed} {label}: orders are due from {owed}"
                f" -- send them to me in private."
            )
    else:
        channel_text = f"{processed} {label}: nobody has anything to order."
    group_lines = [civil_disorder_line(f"{power_label(game_id, p)} was", units) for p, units in sorted(disorder.items())]
    group_lines += [f"{power_label(game_id, p)}: {line}" for p, lines in sorted(lost.items()) for line in lines]
    group_lines += [f"{power_label(game_id, p)}: {waived_line(n, partial)}" for p, (n, partial) in sorted(waived.items())]
    group_lines += [elimination_line(game_id, p) for p in newly]
    group_text = "\n".join(x for x in (vacant_line, unordered_line) if x)
    if group_text:
        group_lines.append(group_text)
    if fold:
        # The group, too, gets one post for the chain (#414), so it is told here what
        # the folded phase does on its own: each unit it disbands for want of a retreat.
        group_lines += [
            f"{power_label(game_id, p)}: {unit} was dislodged and had nowhere to retreat: it was disbanded."
            for p, units in sorted(forced.items())
            for unit in units
        ]
        folded.group = carried.group + group_lines
        folded.turn = carried.turn if carried.started else processed_turn
        folded.phase = carried.phase if carried.started else processed_phase
        folded.last_turn = processed_turn
        folded.message = _close_with_due("\n".join([channel_text, *folded.group]), group_due)
        return folded
    if game_ended:
        group_lines.append(f"{ending_sentence}.")
    if carried.started:
        _post_turn_to_channel(
            game_id,
            _close_with_due("\n".join([channel_text, *carried.group, *group_lines]), group_due),
            carried.turn,
            carried.phase,
            processed_turn,
            **({"game_ended": True} if game_ended else {}),  # only an ending passes it
        )
    else:
        _post_turn_to_channel(
            game_id, _close_with_due("\n".join([channel_text, *group_lines]), group_due),
            processed_turn, processed_phase, **({"game_ended": True} if game_ended else {}),
        )
    return folded


def _turn_news_lines(waived: dict[str, tuple[int, bool]]) -> list[str]:
    """One player's lines about builds waived without their asking, each tagged with
    its power when they hold several. (Units civil disorder or a bounced retreat removed
    are told inside the power's results block, ``turn_results_lines``.)"""
    return [
        (f"As {p}, your " if len(waived) > 1 else "Your ") + waived_line(n, partial)
        for p, (n, partial) in waived.items()
    ]


def send_carried(game_id: str, carried: FoldCarry, *, group: bool = True) -> None:
    """DM the lines a folded turn left for each player (BV2) on their own, when
    no next-phase DM will carry them: the empty phase ended the game, another
    worker processed it first, or processing it raised. Unless ``group`` is off
    (the call that ended the game posts for the chain itself), the group post
    the folded calls held back goes out too, as the last of them would have
    posted it. Best-effort."""
    if group and carried.started:
        _post_turn_to_channel(game_id, carried.message, carried.turn, carried.phase, carried.last_turn)
    for telegram_id, lines in carried.dms.items():
        notify_user(
            telegram_id,
            "\n".join([f"The turn has been processed for game {game_id}.", *lines]),
            game_buttons(game_id),
        )


def turn_results_lines(label: str, outcomes: dict[str, list[str]]) -> list[str]:
    """The turn DM's results block (BW1) for one player's powers, from
    ``GameService.turn_outcomes``: "Your results for Spring 1901 movement:" then a
    line per unit; a player holding several powers gets one block per power, each
    headed "As FRANCE, your results for ...:". A power whose only line is its centre
    change gets that line bare, with no header (CD2)."""
    many = len(outcomes) > 1
    out: list[str] = []
    for power, lines in outcomes.items():
        if all(line.startswith("Centres: ") for line in lines):
            # Nothing but the centre change: the power had no part in this phase (a retreat
            # phase folded in because only a dummy was dislodged), so the line must not sit
            # under a header claiming results for it.
            out.extend(f"As {power}: {line}" if many else line for line in lines)
            continue
        out.append((f"As {power}, your" if many else "Your") + f" results for {label}:")
        out.extend(lines)
    return out


def elimination_line(game_id: Any, power: str) -> str:
    """The table's notice that ``power`` was put out by the turn just processed (BS2)."""
    return f"{power_label(game_id, power)} has been eliminated from game {game_id}: it has no units or supply centres left."


def civil_disorder_line(subject: str, units: list[str]) -> str:
    """One power's civil-disorder removals (``GameService.civil_disorder_disbands``):
    "You were 2 disbands short, so F KIE and A MUN were disbanded (civil disorder)." in
    its player's DM (``subject="You were"``), "GERMANY was 1 disband short, ..." in the
    group. "Short" counts the removals, so it stays true whether the power sent no
    disband, too few, or ones that were void."""
    short = "1 disband" if len(units) == 1 else f"{len(units)} disbands"
    were = "was" if len(units) == 1 else "were"
    return f"{subject} {short} short, so {_join_names(units)} {were} disbanded (civil disorder)."


def waived_line(n: int, partial: bool = False) -> str:
    """A power's builds waived without its asking (BO2, BP1): for want of any
    adjustment orders, "2 builds were waived: no orders came in.", or, when it ordered
    some builds, "1 build was waived: it was not ordered." The DM prefixes "Your",
    the group post the power's name and a colon, as the neighbouring lines do."""
    builds = "build was" if n == 1 else "builds were"
    why = "it was not ordered" if n == 1 and partial else "they were not ordered" if partial else "no orders came in"
    return f"{n} {builds} waived: {why}."


def chosen_waive_line(n: int) -> str:
    """A build the power waived itself, in its own results block (CL1): "1 build waived."
    The group is not told: a waive the power chose is no one's news but its own."""
    return f"{n} build was waived." if n == 1 else f"{n} builds were waived."


def _units(n: int) -> str:
    return f"{n} unit" if n == 1 else f"{n} units"


def turn_message(
    header: str,
    label: str,
    phase_type: str,
    duties: dict[str, dict[str, Any]],
    forced: Optional[dict[str, list[str]]] = None,
    unbuildable: Optional[dict[str, int]] = None,
    no_deadline: Optional[str] = None,
) -> str:
    """The "turn processed" DM for one player, from ``GameService.phase_duties``
    restricted to the powers that player holds and owes orders for.

    Plain text: player DMs are sent without a ``parse_mode``. A movement phase
    says orders are due; a retreat phase names each dislodged unit and where
    it may go; an adjustment phase gives the build or disband count. A player
    with nothing to order in a retreat or adjustment phase is told to wait.

    The DM addresses its reader as "you" (BD4): every power in ``duties`` is
    theirs. Only a player holding more than one power owing orders is told
    which power each line is about.

    ``forced`` (``phase_duties``' ``forced_disbands`` for this player's powers)
    lists dislodged units with nowhere to retreat whose power owes no order
    (BJ2): the player is told they are lost, not asked for anything.

    ``unbuildable`` (``phase_duties``' ``waived_builds`` for this player's powers) maps a
    power owed builds with no free home centre to their count: the player is told they are
    waived (CA2), not asked for anything.

    ``no_deadline`` is ``None`` when the new phase has a deadline. Otherwise a movement
    phase reads "Send your orders for <phase>." followed by this text (" No deadline is
    set.", or "" where the message says so itself), not "Orders are due", which promises
    a time that does not exist.
    """
    if phase_type == "MOVEMENT" and duties:
        if no_deadline is not None:
            return f"{header} Send your orders for {label}.{no_deadline}"
        return f"{header} Orders are due for {label}."
    forced = forced or {}
    if phase_type == "MOVEMENT":  # a power with centres but no unit
        return f"{header} {label}: you have nothing to order this phase; wait for the other powers."
    unbuildable = unbuildable or {}
    lost = trapped_lines(forced, tagged=len(forced) + len(duties) > 1) + unbuildable_lines(
        unbuildable, tagged=len(unbuildable) + len(duties) > 1
    )
    if not duties:
        return "\n".join(
            [f"{header} {label}: you have nothing to order this phase; wait for the other powers.", *lost]
        )
    several = len(duties) > 1
    whose = f" for {_join_names(sorted(duties))}" if several else ""
    if no_deadline is not None:
        lines = [f"{header} {label}: send your orders{whose}.{no_deadline}"]
    else:
        lines = [f"{header} {label}: your orders are due{whose}."]
    for power in sorted(duties):
        duty = duties[power]
        of = f" ({power})" if several else ""
        as_power = f"As {power}, you" if several else "You"
        for retreat in duty.get("retreats", []):
            if retreat["options"]:
                lines.append(
                    f"Your {retreat['unit']}{of} was dislodged: it may retreat to "
                    f"{', '.join(retreat['options'])}, or disband. With no order it is disbanded."
                )
            else:
                lines.append(f"Your {retreat['unit']}{of} was dislodged and has nowhere to retreat: it must disband.")
        if duty.get("build"):
            notes = []
            if duty.get("sites"):
                notes.append(f"free home centres: {', '.join(duty['sites'])}")
            if duty.get("waived"):
                notes.append(f"{duty['waived']} more waived: no free home supply centre")
            note = f" ({'; '.join(notes)})" if notes else ""
            lines.append(f"{as_power} may build {_units(duty['build'])}{note}.")
        if duty.get("disband"):
            lines.append(
                f"{as_power} must disband {_units(duty['disband'])}. "
                "With no order, civil disorder picks which units are disbanded."
            )
    return "\n".join(lines + lost)


def unbuildable_lines(unbuildable: dict[str, int], *, tagged: bool) -> list[str]:
    """One notice per power owed builds it has no free home centre for (CA2); ``tagged``
    names the power, for a player who holds more than one. Worded as the build line is:
    "Your 3 builds are waived: no free home supply centre."."""
    return [
        (f"As {power}, your" if tagged else "Your")
        + f" {n} {'build is' if n == 1 else 'builds are'} waived: no free home supply centre."
        for power, n in sorted(unbuildable.items())
    ]


def trapped_lines(forced: dict[str, list[str]], *, tagged: bool) -> list[str]:
    """One "has nowhere to retreat" notice per unit in ``forced`` (``phase_duties``'
    ``forced_disbands`` for one player's powers, BJ2); ``tagged`` names the power
    after each unit, for a player who holds more than one."""
    return [
        f"Your {unit}{f' ({power})' if tagged else ''} was dislodged and has nowhere to retreat:"
        " it is disbanded, no order needed."
        for power, units in sorted(forced.items())
        for unit in units
    ]


def next_deadline(
    phase_length_seconds: Optional[int], now: Optional[datetime] = None
) -> Optional[datetime]:
    """When a phase armed right now should be processed, or ``None`` for never.

    Used only by ``POST /games/{id}/deadline`` when the caller passes
    ``phase_length_seconds`` with no explicit ``deadline`` -- an explicit ask for
    "a deadline this far out", not an automatic re-arm (Track N: nothing arms a
    deadline after a turn is processed on its own). ``None`` length means the
    24 h default; ``0`` (or negative, defensively) means no deadline at all.
    """
    if phase_length_seconds is None:
        phase_length_seconds = DEFAULT_PHASE_LENGTH_SECONDS
    if phase_length_seconds <= 0:
        return None
    return (now or datetime.now(timezone.utc)) + timedelta(seconds=phase_length_seconds)


def game_schedule(game_id: str) -> Optional[deadline_schedule.DeadlineSchedule]:
    """The game's weekly deadline schedule, or ``None`` if it has none."""
    return deadline_schedule.from_json((game_service.meta(game_id) or {}).get("deadline_schedule"))


def schedule_view(schedule: Optional[deadline_schedule.DeadlineSchedule]) -> Optional[Dict[str, Any]]:
    """The API shape of a schedule: its stored form plus a readable ``description``."""
    if schedule is None:
        return None
    return {**schedule.to_json(), "description": schedule.describe()}


def time_left_text(deadline: datetime, now: Optional[datetime] = None) -> str:
    """How long until ``deadline`` (naive UTC), to the nearest minute: ``"6h"``,
    ``"1d 2h"``, ``"45m"``, ``"2h 30m"``; ``"under a minute"`` when it is that close, ``"already passed"`` after it."""
    now = now or utcnow_naive()
    minutes = round((naive_utc(deadline) - now).total_seconds() / 60)
    if minutes < 0:
        return "already passed"
    if minutes < 1:
        return "under a minute"
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = [f"{n}{u}" for n, u in ((days, "d"), (hours, "h"), (mins, "m")) if n]
    return " ".join(parts[:2] if days else parts)


def format_scheduled_deadline(
    deadline: datetime, schedule: Optional[deadline_schedule.DeadlineSchedule]
) -> str:
    """``format_deadline_utc``, plus the schedule's local time when it is not UTC:
    ``"2026-09-28 13:00 UTC (Mon 16:00 Europe/Helsinki)"``."""
    text = format_deadline_utc(deadline)
    if schedule is None or schedule.tz_name == "UTC":
        return text
    aware = deadline if deadline.tzinfo else deadline.replace(tzinfo=timezone.utc)
    local = aware.astimezone(pytz.timezone(schedule.tz_name))
    return f"{text} ({local:%a %H:%M} {schedule.tz_name})"


def seats_filled(game_id: str, numeric_game_id: int) -> bool:
    """Whether every power has a seat row or is a dummy: the game has started.

    Counted as a set of powers, not rows plus dummies: a seat its player quit
    keeps its row, and the creator may then make that power a dummy, so adding
    the two counts saw one power twice and declared a game with an empty seat
    "full". A vacated row still counts -- the game started when it was taken.
    """
    return not unseated_powers(game_id, numeric_game_id)


DAIDE_GAME_REFUSAL = (
    "This game is played over DAIDE: its powers are held by DAIDE clients, so "
    "nobody can join it, take a seat or act for a power over HTTP."
)


def refuse_if_daide(game_id: str) -> None:
    """409 for an HTTP write that seats someone in, or acts as a power in, the
    DAIDE listener's game (DD2): joins, seat and dummy changes, orders, draw
    votes, wait flags, concessions, deadline votes. Its seats are live DAIDE
    connections held in memory, never seat rows, so such a write would take
    or overwrite what a DAIDE client holds. Reads and an admin's turn
    processing stay allowed. An unknown game passes: the caller says 404."""
    if (game_service.meta(str(game_id)) or {}).get("daide"):
        raise HTTPException(status_code=409, detail=DAIDE_GAME_REFUSAL, headers={"X-Error-Code": "daide_game"})


def unseated_powers(game_id: str, numeric_game_id: int) -> list[str]:
    """The powers with neither a seat row nor dummy status, sorted; empty once
    the table is full (see ``seats_filled``).

    Always empty for the DAIDE listener's game: its seats are live DAIDE
    connections held in memory, never seat rows, so it is exempt."""
    if (game_service.meta(game_id) or {}).get("daide"):
        return []
    seated = {str(p.power_name).upper() for p in db_service.get_players_by_game_id(numeric_game_id)}
    taken = seated | set(game_service.dummy_powers(game_id))
    return sorted(set(game_service.map.initial_ownership.values()) - taken)


def vacant_voters(game_id: str, numeric_game_id: int, needed: Iterable[str]) -> list[str]:
    """Of the powers ``needed`` for a vote, those whose seat is vacant (BL3): a
    row whose player quit, so nobody can vote until it is refilled or made a
    dummy. Sorted."""
    wanted = {str(p).upper() for p in needed}
    return sorted(
        str(p.power_name).upper()
        for p in db_service.get_players_by_game_id(numeric_game_id)
        if p.user_id is None and str(p.power_name).upper() in wanted
    )


def vacant_held_line(game_id: str, numeric_game_id: int, processed_turn: Optional[int] = None) -> str:
    """For a processed movement turn, "ITALY's seat is vacant: its units held." for
    each power whose seat is vacant (a player row whose user quit; not a dummy,
    which civil disorder plays) and which still has units (BL5). A power that submitted orders before quitting is
    left out (``/quit`` keeps pending orders): only one with none in the processed
    turn's order history held for want of orders. ``""`` if none."""
    view = game_service.view(game_id)
    if view is None:
        return ""
    with_units = {str(p).upper() for p, units in (view.get("units_by_power") or {}).items() if units}
    dummies = {str(p).upper() for p in game_service.dummy_powers(game_id)}
    ordered: set[str] = set()
    if processed_turn is not None:
        submitted = game_service.order_history(game_id).get(str(processed_turn), {})
        ordered = {str(p).upper() for p, orders in submitted.items() if orders}
    powers = [
        p for p in vacant_voters(game_id, numeric_game_id, with_units) if p not in dummies and p not in ordered
    ]
    if not powers:
        return ""
    if len(powers) == 1:
        return f"{powers[0]}'s seat is vacant: its units held."
    return f"{_join_names(powers)} have vacant seats: their units held."


def _close_with_due(body: str, due: str) -> str:
    """``body`` closed by the deadline sentence: a one-line text keeps it on the
    same line, a text of several lines gives it its own."""
    if due.startswith(" ") and "\n" in body:
        return body + "\n" + due.removeprefix(" ")
    return body + due


def unordered_held_line(
    game_id: str, numeric_game_id: int, processed_turn: Optional[int] = None, leave_out: Iterable[str] = ()
) -> str:
    """For a movement turn processed because its deadline passed, "ITALY had not
    ordered: its units held." for each seated, non-dummy power that had units on the
    turn's starting board and no orders in its order history (BV3). The units come
    from the turn's own results, which list every unit it started with: the board
    after the turn has lost a dislodged unit. A unit that was dislodged did not
    hold, so a power that lost one is told apart ("GERMANY had not ordered: A MUN
    was dislodged, its other units held."). Vacant seats have their own line
    (``vacant_held_line``). A player's DM leaves out their own powers (``leave_out``:
    they are told "No orders, so ... held." already, CL2). ``""`` if none."""
    view = game_service.view(game_id)
    if view is None or processed_turn is None:
        return ""
    started: dict[str, list[tuple[str, bool]]] = game_service.starting_units(game_id, processed_turn)
    if not started:  # nothing adjudicated yet for this turn: the board as it stands
        started = {str(p).upper(): [("", False)] for p, units in (view.get("units_by_power") or {}).items() if units}
    dislodged = {p: [u for u, lost in units if lost] for p, units in started.items()}
    dislodged = {p: units for p, units in dislodged.items() if units}
    dummies = {str(p).upper() for p in game_service.dummy_powers(game_id)}
    submitted = game_service.order_history(game_id).get(str(processed_turn), {})
    ordered = {str(p).upper() for p, orders in submitted.items() if orders}
    seated = {
        str(p.power_name).upper() for p in db_service.get_players_by_game_id(numeric_game_id) if p.user_id is not None
    }
    skip = {str(p).upper() for p in leave_out}
    powers = sorted((seated & set(started)) - dummies - ordered - skip)
    if not powers:
        return ""
    held = [p for p in powers if p not in dislodged]
    lines: list[str] = []
    if len(held) == 1:
        lines.append(f"{power_label(game_id, held[0])} had not ordered: its units held.")
    elif held:
        lines.append(f"{_join_names([power_label(game_id, p) for p in held])} had not ordered: their units held.")
    for p in powers:
        if p not in dislodged:
            continue
        lost = _join_names(sorted(dislodged[p], key=lambda u: u.split()[-1]))
        verb = "was" if len(dislodged[p]) == 1 else "were"
        rest = len(started[p]) - len(dislodged[p])
        tail = "" if not rest else f", its other {'unit' if rest == 1 else 'units'} held"
        lines.append(f"{power_label(game_id, p)} had not ordered: {lost} {verb} dislodged{tail}.")
    return "\n".join(lines)


def vacant_seat_hint(game_id: str, powers: Iterable[str]) -> str:
    """How to fill a vacant seat, naming the real commands (BL3)."""
    powers = [str(p).upper() for p in powers]
    names = ", ".join(powers)
    arg = powers[0] if len(powers) == 1 else "<power>"
    return (
        f"Vacant: {names}. Someone can take the seat with /replace {game_id} {arg}, "
        f"or the game's creator can make it a dummy with /dummy {game_id} {arg}."
    )


def unseated_message(unseated: list[str]) -> str:
    """Why a turn of a game that is not full cannot be processed (BA6)."""
    count = len(unseated)
    noun = "power is" if count == 1 else "powers are"
    names = ", ".join(str(p).upper() for p in unseated)
    return f"{count} {noun} unseated ({names}): seat players or mark them as dummies."


def announce_game_started(game_id: str, numeric_game_id: int, *, skip_telegram_id: Optional[str] = None) -> bool:
    """Tell the table the game has started (DF3): one DM per seated player naming
    their power, the phase and the first deadline, with the Enter-orders button,
    and a line in the group. Dummies have no player, so no DM.

    Call it after any write that may have filled the table (the last seat taken,
    the last unseated power made a dummy). It fires once per game: the decision is
    ``claim_game_start_announcement``, one conditional UPDATE of the committed row,
    so two requests filling the table at once cannot both announce, and a later
    join, replace or dummy toggle never does. A game that has already run a turn
    started long ago and is not announced. Returns whether it announced.

    Arming a weekly schedule does not wait on the claim: a full table with no
    deadline running (an imported game whose last seat was left unlinked: the
    import claimed the announcement but could not arm) gets its next slot here
    whether or not anything is announced.

    ``skip_telegram_id`` is a player already told in the caller's own reply (the bot
    answering a demo's creator): their DM is left out, the others' sent."""
    if not seats_filled(game_id, numeric_game_id):
        return False
    current = db_service.get_game_by_game_id(game_id)
    if current is not None and current.deadline is None:
        arm_scheduled_deadline(game_id, numeric_game_id)
    meta = game_service.meta(game_id) or {}
    if meta.get("current_turn", 0) > 0 or meta.get("status") == "completed":
        return False
    if not db_service.claim_game_start_announcement(numeric_game_id):
        return False
    # A weekly schedule arms the first deadline now the game has started.
    first = arm_scheduled_deadline(game_id, numeric_game_id)
    if first is None:
        row = db_service.get_game_by_game_id(game_id)
        first = getattr(row, "deadline", None)
    phase = phase_label(str(meta.get("phase_code") or ""))
    due = (
        f" First deadline: {format_scheduled_deadline(first, game_schedule(game_id))}."
        if first is not None
        else ""
    )
    orders = "orders are due" if first is not None else "send your orders. No deadline is set"
    hidden = " It is anonymous: the other players know you only as your power." if is_anonymous(game_id) else ""
    for telegram_id, powers in db_service.get_player_powers_by_telegram_id(numeric_game_id).items():
        if skip_telegram_id is not None and str(telegram_id) == skip_telegram_id:
            continue
        notify_user(
            telegram_id,
            f"Game {game_id} has started! You play {' and '.join(powers)}. "
            f"It is {phase}: {orders}.{due}{hidden}",
            game_buttons(game_id),
        )
    post_to_game_group(
        game_id,
        f"🎮 Game {game_id} is full -- the game has begun! Orders go to me in private.{due}",
        GroupPost.ROUTINE,
        dm_start=f"orders_{game_id}",
    )
    return True


def require_started(game_id: str) -> None:
    """409 until the game has started (BL1): orders, draw votes and concessions
    wait for the full table -- every power seated or a dummy. A power conceding
    in the lobby used to be dead once the table filled.

    Started means the table is full now, or a turn has been processed: a game
    that has run a turn has started even if a dummy seat was reopened since
    (that only holds up processing, ``process_turn``'s own check). A seat its
    player quit still counts as seated (``seats_filled``). A finished game is
    left to the service, which says how it ended."""
    row = db_service.get_game_by_game_id(game_id)
    meta = game_service.meta(game_id) or {}
    if row is None or meta.get("status") == "completed" or meta.get("current_turn", 0) > 0:
        return  # unknown: the caller says 404; finished: the service says how
    unseated = unseated_powers(game_id, int(row.id))
    if unseated:
        raise HTTPException(
            status_code=409,
            detail=f"Game {game_id} hasn't started: {unseated_message(unseated)}",
            headers={"X-Error-Code": "seats_unfilled"},
        )


def require_not_eliminated(game_id: str, power: str, action: str) -> None:
    """409 when ``power`` is out of a game still being played (BL2): it conceded,
    or lost its last unit and centre. ``action`` finishes the sentence: "it can
    no longer send messages"."""
    if game_service.is_eliminated(game_id, power):
        raise HTTPException(
            status_code=409,
            detail=f"{power.upper()} has been eliminated from game {game_id}; {action}.",
        )


def require_game_running(game_id: str) -> None:
    """409 once the game has ended: a finished game takes no new player messages
    (its history stays readable)."""
    view = game_service.view(str(game_id))
    if view is not None and view["status"] == "COMPLETED":
        raise HTTPException(status_code=409, detail=f"Game {game_id} has ended; messages can no longer be sent.")


def notify_last_power_standing(
    game_id: str,
    numeric_game_id: int,
    winner: Optional[str],
    *,
    cause: str,
    only_dummies: bool = False,
    exclude_telegram_id: Optional[str] = None,
) -> None:
    """Announce a game a power leaving ended: one power is left, and it wins
    (BL2), or ``winner`` is ``None`` and nobody is -- the last powers conceded
    at the same moment (BL6), or ``only_dummies`` are left, with nobody to play
    them (BZ4). ``cause`` is what ended it ("FRANCE has conceded", "ITALY is
    now played by civil disorder").

    Like a draw this ends the game without a processed turn, so it settles the
    deadline and the caches itself (``_settle_ended_game``) and is not
    ``notify_turn_processed``. The write is committed; every send is
    best-effort."""
    ended = f"{cause}, and game {game_id} has ended"
    if winner is None:
        nobody = "only civil-disorder powers are left" if only_dummies else "no power is left"
        text = f"{ended}: {nobody}, so nobody wins."
    else:
        text = f"{ended}: {power_label(game_id, winner)} is the last power standing and wins."
    if winner is None:
        # BL7: DAIDE clients get the bare `DRW` (game over, no solo) once.
        _notify_daide_drawn(game_id)
    _settle_ended_game(game_id, numeric_game_id)
    try:
        notify_players(
            numeric_game_id,
            text,
            exclude_telegram_id=exclude_telegram_id,
            buttons=game_buttons(game_id, ended=True),
            own=lambda powers: (
                f"{ended}: you are the last power standing and win."
                if winner is not None and winner in powers
                else None
            ),
        )
    except (SQLAlchemyError, OSError) as e:
        scheduler_logger.error(f"Failed to notify the end of game {game_id}: {e}")
    # The header says the game ended; the body does not repeat it.
    group_text = text.replace(f", and game {game_id} has ended:", ":", 1)
    post_to_game_group(game_id, f"🏆 Game {game_id} has ended\n{group_text}", GroupPost.IMPORTANT)


def announce_game_left(
    game_id: str, how: str, *, cause: str, exclude_telegram_id: Optional[str] = None
) -> None:
    """Announce a game that a power leaving play ended -- a concession, or a
    seat made a dummy -- ``how`` being ``GameService.ending``'s: a completed
    draw quorum is announced as any agreed draw (``announce_draw``, BZ1), the
    rest by ``notify_last_power_standing``. ``cause`` leads the text."""
    row = db_service.get_game_by_game_id(game_id)
    ending = game_service.ending(game_id)
    if row is None or ending is None:
        return
    if how == "draw":
        announce_draw(
            game_id, int(row.id), ending["winners"], cause=cause, exclude_telegram_id=exclude_telegram_id
        )
        return
    winners = ending["winners"]
    notify_last_power_standing(
        game_id,
        int(row.id),
        winners[0] if winners else None,
        cause=cause,
        only_dummies=how == "only_dummies",
        exclude_telegram_id=exclude_telegram_id,
    )


def scheduled_deadline(game_id: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """The deadline a phase beginning now gets: the next slot of the game's
    weekly schedule, or ``None`` when it has none (or is over)."""
    meta = game_service.meta(game_id) or {}
    schedule = deadline_schedule.from_json(meta.get("deadline_schedule"))
    if schedule is None or meta.get("status") != "active":
        return None
    return schedule.next_deadline(now or datetime.now(timezone.utc))


def arm_scheduled_deadline(game_id: str, numeric_game_id: int) -> Optional[datetime]:
    """Set the current phase's deadline to the schedule's next slot, when the
    game has a schedule and every seat is filled. Returns what it set, or
    ``None`` (nothing changed)."""
    if not seats_filled(game_id, numeric_game_id):
        return None
    deadline = scheduled_deadline(game_id)
    if deadline is not None:
        db_service.update_game_deadline(numeric_game_id, deadline)
        invalidate_cache(f"games/{game_id}")
    return deadline


class DeadlineProposalError(ValueError):
    """A deadline-proposal request that cannot be honoured given the game's
    current state (already one pending, none pending, wrong power, game
    missing). Routes map this to a 400/404; caller identity/authorization is
    checked separately, before any of these functions are called."""


def naive_utc(value: datetime) -> datetime:
    """``value`` as naive UTC, the storage form (a naive input is taken to be UTC
    already). Handing Postgres an aware value would store it shifted to the
    connection's session timezone."""
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def utc_iso(value: Optional[datetime]) -> Optional[str]:
    """An API timestamp as aware UTC ISO (``2026-10-27T18:00:00+00:00``), or None.

    Storage is naive UTC (``utcnow_naive``); a bare ISO string would be read as
    the viewer's local time by a browser, so every deadline the API returns
    goes through here. A naive value is UTC; an aware one is converted.
    """
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return aware.astimezone(timezone.utc).isoformat()


def deadline_proposal_view(proposal: Dict[str, Any], active: frozenset[str]) -> Dict[str, Any]:
    """The proposal, decorated with tallies against the current active-power set."""
    votes = proposal.get("votes") or {}
    yes = sorted(p for p, v in votes.items() if v == "yes" and p in active)
    no = sorted(p for p, v in votes.items() if v == "no" and p in active)
    return {
        "proposed_by": proposal.get("proposed_by"),
        "value_hours": proposal.get("value_hours"),
        "yes_votes": yes,
        "no_votes": no,
        "active_powers": sorted(active),
        "needed_for_majority": len(active) // 2 + 1 if active else 0,
        "vote_deadline": proposal.get("vote_deadline"),
        "created_at": proposal.get("created_at"),
    }


def _deadline_vote_outcome(votes: Dict[str, str], active: frozenset[str]) -> Optional[str]:
    """``"accepted"``, ``"rejected"``, or ``None`` (still undecided).

    Majority, not unanimity, of ``active`` -- the same population a draw
    vote's quorum uses (non-eliminated, with a unit). "Rejected" fires the
    moment a yes-majority becomes mathematically impossible (enough no-votes
    that the remaining undecided powers voting yes couldn't reach it), so a
    proposal that will obviously never pass doesn't sit pending forever
    without an expiry set.
    """
    n = len(active)
    if n == 0:
        return None
    needed = n // 2 + 1
    yes = sum(1 for p, v in votes.items() if v == "yes" and p in active)
    no = sum(1 for p, v in votes.items() if v == "no" and p in active)
    if yes >= needed:
        return "accepted"
    if no > n - needed:
        return "rejected"
    return None


# Same ceiling the bot's /deadline enforces for both a unilateral set and a
# proposal: 30 days.
MAX_DEADLINE_PROPOSAL_HOURS = 24 * 30


def _check_proposal_hours(name: str, value: Optional[float]) -> None:
    """Refuse a non-finite, non-positive or over-long ``hours``/``vote_hours``.

    Until this check the API took any float: a negative ``hours`` that won its
    vote set a deadline in the past (the scheduler then processed the turn on
    its next tick), and ``NaN``/``Infinity``/``1e12`` raised out of
    ``timedelta`` as a 500 -- for ``hours``, only when the deciding vote came
    in, after the proposal had already been cleared.
    """
    if value is None:
        return
    if not math.isfinite(value) or not 0 < value <= MAX_DEADLINE_PROPOSAL_HOURS:
        raise DeadlineProposalError(
            f"{name} must be more than 0 and at most {MAX_DEADLINE_PROPOSAL_HOURS} (30 days)"
        )


def format_deadline_utc(deadline: Optional[datetime]) -> str:
    """``"2026-09-25 07:33 UTC"``, or ``"no deadline"`` -- for player notifications."""
    if deadline is None:
        return "no deadline"
    aware = deadline if deadline.tzinfo else deadline.replace(tzinfo=timezone.utc)
    return aware.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def propose_deadline(
    game_id: str,
    numeric_game_id: int,
    power: str,
    value_hours: Optional[float],
    vote_hours: Optional[float],
) -> Dict[str, Any]:
    """Start a majority vote to change (or, with ``value_hours=None``, clear)
    this game's deadline.

    Only one proposal may be pending per game at a time -- a second attempt is
    refused until the first resolves (majority, its own expiry, or the
    proposer withdrawing it via ``withdraw_deadline_proposal``). The
    proposer's own yes vote is cast automatically, the same way casting the
    deciding draw-vote is the whole action in
    ``GameService.submit_draw_vote`` -- there is no separate "now confirm it"
    step. Unlike a draw vote this needs only a majority, not unanimity, of the
    same active-power population (see ``_deadline_vote_outcome``): a pace
    change should move with most of the table, not require the one holdout to
    agree, the way ending the game outright does.
    """
    power = power.upper()
    active = game_service.active_powers(game_id)
    if active is None:
        raise DeadlineProposalError(f"game {game_id} not found")
    if power not in active:
        raise DeadlineProposalError(f"{power} is not an active power in game {game_id}")

    def propose(current: Optional[Dict[str, Any]]) -> DeadlineProposalChange:
        if current is not None:
            raise DeadlineProposalError(
                f"A deadline proposal is already pending in game {game_id}; it must "
                f"resolve or be withdrawn (/deadline {game_id} withdraw) first."
            )
        _check_proposal_hours("hours", value_hours)
        _check_proposal_hours("vote_hours", vote_hours)
        now = datetime.now(timezone.utc)
        proposal: Dict[str, Any] = {
            "proposed_by": power,
            "value_hours": value_hours,
            "votes": {power: "yes"},
            "vote_deadline": (now + timedelta(hours=vote_hours)).isoformat() if vote_hours else None,
            "created_at": now.isoformat(),
        }
        # A one-active-power edge case resolves on the spot.
        if _deadline_vote_outcome(proposal["votes"], active) == "accepted":
            return _accepted(proposal, active)
        return DeadlineProposalChange(proposal, {"status": "pending", **deadline_proposal_view(proposal, active)})

    return _run_proposal_change(game_id, numeric_game_id, propose)


def _accepted(proposal: Dict[str, Any], active: frozenset[str]) -> DeadlineProposalChange:
    """Clear an accepted proposal and set the deadline it asked for, together."""
    value_hours = proposal.get("value_hours")
    deadline = None if value_hours is None else datetime.now(timezone.utc) + timedelta(hours=value_hours)
    return DeadlineProposalChange(
        None,
        {"status": "accepted", "deadline": utc_iso(deadline), **deadline_proposal_view(proposal, active)},
        set_deadline=True,
        deadline=deadline,
    )


def _modify_proposal(
    game_id: str, change: Callable[[Optional[Dict[str, Any]]], DeadlineProposalChange]
) -> DeadlineProposalChange:
    """``modify_deadline_proposal``, with its "game not found" ``ValueError``
    turned into a ``DeadlineProposalError`` the routes answer."""
    try:
        return db_service.modify_deadline_proposal(game_id, change)
    except ValueError as e:
        if isinstance(e, DeadlineProposalError):
            raise
        raise DeadlineProposalError(str(e)) from e


def _run_proposal_change(
    game_id: str,
    numeric_game_id: int,
    change: Callable[[Optional[Dict[str, Any]]], DeadlineProposalChange],
) -> Dict[str, Any]:
    """Run ``change`` under the row lock (``modify_deadline_proposal``). A new
    deadline gets its own 10-minute reminder, as ``POST .../deadline`` does:
    writing it clears ``games.reminded_deadline``."""
    return _modify_proposal(game_id, change).result


def vote_on_deadline_proposal(
    game_id: str, numeric_game_id: int, power: str, vote: bool
) -> Dict[str, Any]:
    """Cast (or change) ``power``'s yes/no vote on the pending deadline
    proposal. Resolves immediately once a majority is reached either way:
    ``"accepted"`` applies the proposed deadline and clears the proposal;
    ``"rejected"`` (a yes-majority is no longer mathematically possible)
    clears it with nothing changed.
    """
    power = power.upper()
    active = game_service.active_powers(game_id)
    if active is None:
        raise DeadlineProposalError(f"game {game_id} not found")

    def cast(current: Optional[Dict[str, Any]]) -> DeadlineProposalChange:
        if current is None:
            raise DeadlineProposalError(f"No deadline proposal is pending in game {game_id}")
        if power not in active:
            raise DeadlineProposalError(f"{power} is not an active power in game {game_id}")
        proposal = {**current, "votes": {**(current.get("votes") or {}), power: "yes" if vote else "no"}}
        outcome = _deadline_vote_outcome(proposal["votes"], active)
        if outcome == "accepted":
            return _accepted(proposal, active)
        if outcome == "rejected":
            return DeadlineProposalChange(None, {"status": "rejected", **deadline_proposal_view(proposal, active)})
        return DeadlineProposalChange(proposal, {"status": "pending", **deadline_proposal_view(proposal, active)})

    return _run_proposal_change(game_id, numeric_game_id, cast)


def withdraw_deadline_proposal(game_id: str, power: str) -> Dict[str, Any]:
    """Cancel the pending proposal. Only its original proposer may."""
    power = power.upper()
    active = game_service.active_powers(game_id) or frozenset()

    def withdraw(current: Optional[Dict[str, Any]]) -> DeadlineProposalChange:
        if current is None:
            raise DeadlineProposalError(f"No deadline proposal is pending in game {game_id}")
        if current.get("proposed_by") != power:
            raise DeadlineProposalError(
                f"Only {current.get('proposed_by')}, who proposed it, can withdraw it"
            )
        return DeadlineProposalChange(None, {"status": "withdrawn", **deadline_proposal_view(current, active)})

    return _modify_proposal(game_id, withdraw).result


def release_deadline_proposal(game_id: str, power: str) -> Optional[str]:
    """``power``'s seat was vacated or made a dummy: withdraw the pending
    deadline proposal if it made it, else drop its vote on it. Returns
    ``"withdrawn"``, ``"vote_cleared"``, or ``None`` when it had no part in one.

    Dropping a vote never decides the proposal: acceptance counts only yes
    votes, so losing one cannot pass it, and a proposal that was not yet
    rejected is not rejected by losing a no."""
    power = power.upper()

    def release(current: Optional[Dict[str, Any]]) -> DeadlineProposalChange:
        if current is None:
            return DeadlineProposalChange(None, {"status": None})
        if current.get("proposed_by") == power:
            return DeadlineProposalChange(None, {"status": "withdrawn"})
        votes = current.get("votes") or {}
        if power not in votes:
            return DeadlineProposalChange(current, {"status": None})
        kept = {p: v for p, v in votes.items() if p != power}
        return DeadlineProposalChange({**current, "votes": kept}, {"status": "vote_cleared"})

    status: Optional[str] = _modify_proposal(game_id, release).result["status"]
    return status


def expire_deadline_proposals(now: datetime) -> None:
    """Clear any pending deadline proposal whose own vote window has passed
    without reaching majority.

    Called from the scheduler loop alongside ``process_due_deadlines``:
    failing a stalled vote here is the only way one with no majority yet and
    an expiry set ever resolves on its own. A proposal with no expiry
    (``vote_hours`` omitted at propose time) is untouched -- it simply stays
    pending until it reaches majority or someone withdraws it, same as a draw
    vote never expires on its own either.
    """
    try:
        for game in db_service.get_games_with_pending_deadline_proposals():
            proposal = game.pending_deadline_proposal or {}
            vote_deadline_raw = proposal.get("vote_deadline")
            if not vote_deadline_raw:
                continue
            try:
                vote_deadline = datetime.fromisoformat(vote_deadline_raw)
            except ValueError:
                continue
            if vote_deadline.tzinfo is None:
                vote_deadline = vote_deadline.replace(tzinfo=pytz.UTC)
            if vote_deadline > now:
                continue
            game_id_str = str(game.game_id)

            def expire(current: Optional[Dict[str, Any]], seen: Dict[str, Any] = proposal) -> DeadlineProposalChange:
                # Only the proposal this sweep judged expired: a vote may have
                # decided it, or a new one replaced it, since it was read.
                if current != seen:
                    return DeadlineProposalChange(current, {"expired": False})
                return DeadlineProposalChange(None, {"expired": True})

            if not db_service.modify_deadline_proposal(game_id_str, expire).result["expired"]:
                continue
            try:
                proposer = str(proposal.get("proposed_by")).upper()
                notify_players(
                    int(game.id),
                    f"The deadline proposal in game {game_id_str} (from "
                    f"{power_label(game_id_str, proposer)}) expired without a majority; nothing changed.",
                    # The proposer reads "Your deadline proposal" (BD4).
                    own=lambda powers, mine=proposer, gid=game_id_str: (
                        f"Your deadline proposal in game {gid} expired without a majority; nothing changed."
                        if mine in powers
                        else None
                    ),
                    # An out power had no vote on it, as with the proposal itself (CD1).
                    skip_out=True,
                )
            except Exception:  # noqa: BLE001 -- boundary: the proposal is already expired; the notice is a side effect
                scheduler_logger.exception(
                    "Failed to notify expired deadline proposal for game %s", game_id_str
                )
    except Exception:  # noqa: BLE001 -- boundary: scheduler loop must survive one bad iteration
        scheduler_logger.exception("Error expiring deadline proposals")


def finish_processed_turn(
    game_id: str,
    numeric_game_id: int,
    *,
    prev_phase_code: Optional[str],
    trigger: str,
    exclude_telegram_id: Optional[str] = None,
    fold: bool = False,
    carried: Optional[FoldCarry] = None,
    caller_lines: Optional[list[str]] = None,
    had_deadline: bool = False,
) -> FoldCarry:
    """Everything that follows a successful ``GameService.process_turn``, for
    **every** trigger: the manual route, the deadline scheduler, and W10's
    auto-processing. Callers reach it through ``after_turn_processed``.

    ``fold`` (the new phase needs nobody and runs next, BV2) arms no
    deadline -- the phase after the empty one arms one or says there is none --
    and returns the players' DM lines instead of sending them; ``carried``
    is what the previous, folded call returned (``notify_turn_processed``).

    ``had_deadline`` is whether the processed phase had a deadline
    (``process_turn``'s ``deadline_spent``): ``save_state`` spent it with the
    phase change (DH3), so the row no longer says.

    Each of these steps was once done by only one trigger -- the cache
    invalidation, the notification fan-out (G3) -- and the deadline
    path never told players when its turn ended the game. One function, three
    callers, so they cannot drift again.
    """
    _notify_daide_processed(game_id, prev_phase_code)
    invalidate_cache(f"games/{game_id}")
    view = game_service.view(game_id)
    meta = game_service.meta(game_id) or {}
    # The new board's map_snapshots row was written with the turn itself
    # (``GameRepo.save_state``, DE4), not here under a re-read turn number.
    # A deadline is scoped to the phase it was set for (Track N): save_state
    # spent it with the phase (DH3). Only a weekly schedule the players set
    # arms the next one.
    game_ended = view is not None and view["status"] == "COMPLETED"
    # Each player's cached game list shows the game's phase, turn and status.
    try:
        for telegram_id_val in db_service.get_player_telegram_ids(numeric_game_id):
            invalidate_cache(f"users/{telegram_id_val}")
    except SQLAlchemyError as e:
        scheduler_logger.error(f"Failed to read the players of game {game_id} after its turn: {e}")
    next_deadline_at = None if game_ended or fold else scheduled_deadline(game_id)
    if next_deadline_at is not None:
        # Nothing to clear otherwise: writing None would wipe a deadline set
        # for the new phase since save_state.
        db_service.update_game_deadline(numeric_game_id, next_deadline_at)
    # Wait flags ("don't process *this* phase yet", W10) were cleared with the
    # phase by ``save_state``; clearing them again here wiped flags already
    # raised for the new phase.
    current_turn = int(meta.get("current_turn", 0) or 0)
    return notify_turn_processed(
        game_id,
        numeric_game_id,
        trigger=trigger,
        game_ended=game_ended,
        exclude_telegram_id=exclude_telegram_id,
        deadline_cleared=had_deadline and next_deadline_at is None and not fold,
        next_deadline_text=(
            format_scheduled_deadline(next_deadline_at, game_schedule(game_id))
            if next_deadline_at is not None
            else None
        ),
        # save_state keys a turn's history by the counter *before* it increments.
        processed_turn=current_turn - 1 if current_turn > 0 else None,
        processed_phase=prev_phase_code,
        fold=fold,
        carried=carried,
        caller_lines=caller_lines,
    )


def after_turn_processed(
    game_id: str,
    numeric_game_id: int,
    *,
    prev_phase_code: Optional[str],
    trigger: str,
    exclude_telegram_id: Optional[str] = None,
    caller_lines: Optional[list[str]] = None,
    had_deadline: bool = False,
) -> int:
    """Finish a turn ``GameService.process_turn`` just processed
    (``finish_processed_turn``), then process at once every phase after it that
    needs nobody (BV2, ``GameService.phase_needs_nobody``): a retreat phase whose
    only dislodged units have nowhere to go, an adjustment phase in which only
    dummies build or disband. Such a phase would otherwise wait for the deadline
    or a manual process, though nothing can change before then. ``auto_process``
    does not matter. Returns how many such phases it processed.

    Each runs through the same phase-checked ``process_turn`` as any turn; a
    ``StaleGameError`` means another worker processed it first, and that
    worker finishes it. Every processed phase gets its snapshot, but the players
    get one DM and the group one post, for the phase that needs them: the earlier
    phases' lines (results, a trapped unit's disband notice) are folded into it.
    The deadline is armed once, for that last phase, and the "No deadline is
    set" notice goes with it when the phase the players ordered had one
    (``had_deadline``, ``process_turn``'s ``deadline_spent``).

    The one helper the manual route, the deadline scheduler and auto-processing
    all finish a turn through.

    ``caller_lines``, if given, collects the results lines of the caller
    (``exclude_telegram_id``), who gets no DM: the manual route returns them."""
    carried = FoldCarry()
    processed = 0
    while True:
        # The phase is read before it is checked, and that phase is the one
        # processed: read after, it could be the phase another worker moved
        # the game on to, which would then be processed with no orders.
        checked_phase = (game_service.meta(game_id) or {}).get("phase_code")
        empty = (
            processed < MAX_AUTO_PHASES
            and game_service.phase_needs_nobody(game_id)
            and seats_filled(game_id, numeric_game_id)
        )
        carried = finish_processed_turn(
            game_id,
            numeric_game_id,
            prev_phase_code=prev_phase_code,
            trigger=trigger,
            exclude_telegram_id=exclude_telegram_id,
            fold=empty,
            carried=carried,
            caller_lines=caller_lines,
            had_deadline=had_deadline,
        )
        if not empty:
            return processed
        prev_phase_code = checked_phase
        try:
            result = game_service.process_turn(game_id, expected_phase_code=prev_phase_code)
        except (StaleGameError, GameOverError):
            # Someone else processed it (or ended the game): their DM will not
            # carry these lines, so they go out on their own.
            send_carried(game_id, carried)
            return processed
        except Exception:  # noqa: BLE001 -- boundary: the turn before is committed and must still be finished
            # The game stays in the empty phase. It gets the deadline a phase
            # gets (save_state spent the one before and the folded call armed
            # none), and the lines the turn before it produced still reach its
            # players. Only a schedule arms one: writing None would wipe a
            # deadline a player set for the empty phase meanwhile.
            if (next_deadline := scheduled_deadline(game_id)) is not None:
                db_service.update_game_deadline(numeric_game_id, next_deadline)
            invalidate_cache(f"games/{game_id}")
            send_carried(game_id, carried)
            empty_phase_failed(game_id, numeric_game_id, prev_phase_code)
            return processed
        had_deadline = had_deadline or bool(result.get("deadline_spent"))
        processed += 1


def empty_phase_failed(game_id: str, numeric_game_id: int, phase_code: Optional[str]) -> None:
    """BX2: processing a phase that needs nobody raised (in ``after_turn_processed``
    or ``process_if_phase_needs_nobody``; call it from the ``except`` branch, so
    the log carries the traceback). The game stays in that phase.

    The error is logged at ERROR, which ``install_admin_alerts`` DMs to the
    maintainer. The players (DM) and the game's group are told that the phase
    could not be processed automatically, that the game's creator can move it on
    with "Process turn now", and when its deadline will try again -- or, with no
    deadline set, that the game waits for that. No fallback deadline is armed:
    deadlines exist only when set or scheduled (Track N), and the creator's
    process or a deadline they set runs the same ``process_turn`` a timer would.

    One notice per failure, never on a timer: these branches are reached only
    from a processed turn or a player's change (a dummy, a concession, a join),
    and the deadline scheduler's own failure branch sends nothing."""
    scheduler_logger.exception("Failed to process empty phase %s of game %s", phase_code, game_id)
    label = phase_label(phase_code) if phase_code else "the current phase"
    try:
        row = db_service.get_game_by_id(numeric_game_id)
    except SQLAlchemyError as e:
        # The change that led here is committed: a failed read only drops the
        # deadline sentence, it must not turn the caller's 200 into a 500.
        scheduler_logger.error(f"Failed to read the deadline of stuck game {game_id}: {e}")
        when = ""
    else:
        deadline = row.deadline if row is not None else None
        when = " " + (
            f"Otherwise it is processed at its deadline, {format_scheduled_deadline(deadline, game_schedule(game_id))}."
            if deadline is not None
            else "No deadline is set, so until then the game waits."
        )
    text = (
        f"⚠️ Game {game_id}: nobody has anything to order in {label}, but it could not be "
        f"processed automatically. The game's creator can move it on with ⚙️ Process turn now "
        f"in the game menu (or Process turn on the web game page).{when}"
    )
    try:
        notify_players(numeric_game_id, text, buttons=game_buttons(game_id))
    except (SQLAlchemyError, OSError) as e:
        scheduler_logger.error(f"Failed to notify the stuck phase of game {game_id}: {e}")
    post_to_game_group(game_id, text, GroupPost.ROUTINE)


# Cap on phases one auto-processing call may run back to back. A retreat or
# adjustment phase in which nobody but dummies has anything to do is complete
# the moment it starts, so it runs at once; the cap only stops a pathological
# loop.
MAX_AUTO_PHASES = 6


def process_if_phase_needs_nobody(game_id: str, numeric_game_id: int) -> int:
    """BX1: process the current phase now if it needs nobody
    (``GameService.phase_needs_nobody``) and every seat is filled, whatever
    ``auto_process`` says. ``after_turn_processed`` does this for a phase a
    processed turn leads into; this is for a phase that became empty some other
    way -- the creator made the only power still owing a retreat, build or
    disband a dummy, or that power conceded -- and would otherwise wait for its
    deadline, or, with no deadline, for ever. Call it after the change is
    committed and announced, so the players read the change before the turn it
    caused. Returns how many phases it processed.

    The same phase-checked ``process_turn`` and ``after_turn_processed`` as
    every other trigger: a ``StaleGameError`` or ``GameOverError`` means
    another worker processed it (or the game ended) first. An error processing
    it leaves the phase as it was, under its current deadline; the change that
    led here is committed and its route still succeeds.

    The phase is read before it is checked: read after, it could be the phase
    another trigger has just moved the game on to, which would then be
    processed with no orders. Read first, a phase that moved on is a
    ``StaleGameError``."""
    prev_phase_code = (game_service.meta(game_id) or {}).get("phase_code")
    if not (game_service.phase_needs_nobody(game_id) and seats_filled(game_id, numeric_game_id)):
        return 0
    try:
        result = game_service.process_turn(game_id, expected_phase_code=prev_phase_code)
    except (StaleGameError, GameOverError):
        return 0
    except Exception:  # noqa: BLE001 -- boundary: the change that emptied the phase is committed
        empty_phase_failed(game_id, numeric_game_id, prev_phase_code)
        return 0
    return 1 + after_turn_processed(
        game_id,
        numeric_game_id,
        prev_phase_code=prev_phase_code,
        trigger="auto",
        had_deadline=bool(result.get("deadline_spent")),
    )


def daide_unheld_powers(game_id: str) -> frozenset[str]:
    """In the DAIDE listener's game, the powers no DAIDE client holds (EK2):
    they play by civil disorder and the turn does not wait for them. Empty for
    every other game, and when no listener is up."""
    if daide_server is None:
        return frozenset()
    return daide_server.absent_powers(game_id)


def maybe_auto_process(game_id: str) -> int:
    """W10: process the turn now if the game has ``auto_process`` on, every power
    that has something to order has submitted, nobody has asked to wait, and
    every power is seated or a dummy (``seats_filled``). In the DAIDE listener's
    game the powers no DAIDE client holds are not waited on (``daide_unheld_powers``).
    Repeats while the next phase is complete from the start. Returns how many
    phases were processed (0 almost always).

    Called after every order submission (a DAIDE `SUB` too), a wait flag being
    cleared (a DAIDE `GOF` too), auto-process
    being switched on, a seat becoming a dummy, and a turn processed by the
    deadline or by hand (whose next phase may need nothing from anyone). Two last orders arriving
    together both see "ready"; ``expected_phase_code`` in ``save_state`` lets
    exactly one process it and the other gets ``StaleGameError``, which here just
    means "someone else did it". A wait flag raised after the readiness check is
    seen on the locked row (``honour_wait_flags``, DH4): ``WaitFlagRaisedError``,
    also a ``StaleGameError``, means "not ready after all" -- nothing was
    written, so the orders, the deadline and the flag stand, and nobody is told.
    """
    processed = 0
    row = db_service.get_game_by_game_id(game_id)
    # A game is not processed until every power is seated or a dummy (BA6).
    # Checked once: no step below unseats a power.
    if row is None or not seats_filled(game_id, int(row.id)):
        return 0
    while processed < MAX_AUTO_PHASES:
        # Read before the readiness check (see ``process_if_phase_needs_nobody``).
        prev_phase_code = (game_service.meta(game_id) or {}).get("phase_code")
        # One set for the readiness check and the locked write, so a flag the
        # check ignored cannot refuse the write (a WaitFlagRaisedError for ever).
        absent = daide_unheld_powers(game_id)
        if not game_service.ready_to_auto_process(game_id, absent=absent):
            break
        try:
            result = game_service.process_turn(
                game_id, expected_phase_code=prev_phase_code, honour_wait_flags=True, absent=absent
            )
        except (StaleGameError, GameOverError):
            break
        processed += 1
        row = db_service.get_game_by_game_id(game_id)
        if row is None:  # deleted between the two calls
            break
        processed += after_turn_processed(
            game_id,
            int(row.id),
            prev_phase_code=prev_phase_code,
            trigger="auto",
            had_deadline=bool(result.get("deadline_spent")),
        )
    return processed


def skip_deadline_for_empty_seats(
    game_id: str,
    numeric_game_id: int,
    unseated: list[str],
    seen_deadline: datetime,
    seen_phase: str | None,
) -> None:
    """A deadline passed in a game with empty seats (BA6): the turn is not
    processed, the deadline is spent -- a weekly schedule moves to its next
    slot, a one-off deadline is cleared -- so the scheduler does not find it
    again every tick, and the players and the game's group are told why
    nothing happened. Filling the last unseated power arms a scheduled
    deadline again (``arm_scheduled_deadline``, from the join that completes
    the table). That join always makes a new seat row: a seat its player quit
    keeps its row and still counts as seated (``seats_filled``), so a vacated
    seat never brings a game here -- its deadline keeps running, the turn is
    processed at it with that power's units holding, and retaking the seat has
    nothing to re-arm.

    The deadline is spent only if it is still ``seen_deadline`` in
    ``seen_phase`` (BP2): a seat filled since the scheduler's re-check may have
    armed a fresh deadline, which this must neither overwrite nor answer with
    a "waits for a full table" notice."""
    next_slot = scheduled_deadline(game_id)
    if not db_service.replace_game_deadline_if_unchanged(numeric_game_id, seen_deadline, seen_phase, next_slot):
        scheduler_logger.info(
            "Game %s's deadline changed while the scheduler skipped it for empty seats; leaving it.", game_id
        )
        return
    scheduler_logger.info("Deadline for game %s passed with seats unfilled; not processing.", game_id)
    invalidate_cache(f"games/{game_id}")
    if next_slot is not None:
        after = f"The next deadline is {format_scheduled_deadline(next_slot, game_schedule(game_id))}."
    else:
        after = "Set a new deadline once the table is full."
    text = (
        f"⏰ Game {game_id}: the deadline passed, but the turn waits for a full table. "
        f"{unseated_message(unseated)} {after}"
    )
    notify_players(numeric_game_id, text, buttons=game_buttons(game_id))
    post_to_game_group(game_id, text, GroupPost.ROUTINE)


def _deadline_still_due(game_pk: int, seen_phase: str | None, now: datetime) -> bool:
    """Whether the game is still in ``seen_phase`` with a deadline at or before
    ``now``, read fresh from the database. ``now`` is timezone-aware UTC."""
    fresh = db_service.get_game_by_id(game_pk)
    if fresh is None or fresh.status != 'active' or fresh.phase_code != seen_phase:
        return False
    deadline = fresh.deadline
    if deadline is None:
        return False
    if deadline.tzinfo is None or deadline.tzinfo.utcoffset(deadline) is None:
        deadline = deadline.replace(tzinfo=pytz.UTC)
    return bool(deadline <= now)


def process_due_deadlines(now: datetime) -> None:
    """
    Process all games with deadlines <= now. Used by the scheduler and for testing.
    A power that had not ordered has its units held and the turn notice names it
    (``unordered_held_line``); nobody is marked inactive.
    """
    try:
        games = db_service.get_games_with_deadlines_and_active_status()
        for game in games:
            deadline = getattr(game, 'deadline', None)  # type: ignore
            game_id_val = getattr(game, 'id', None)  # type: ignore
            if game_id_val is None:
                continue  # skip games with no id
            if deadline is not None:
                # Ensure both deadline and now are timezone-aware (UTC)
                if deadline.tzinfo is None or deadline.tzinfo.utcoffset(deadline) is None:
                    deadline = deadline.replace(tzinfo=pytz.UTC)
                if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
                    now = now.replace(tzinfo=pytz.UTC)
                if deadline <= now:
                    game_id_str = str(getattr(game, 'game_id', None) or game_id_val)
                    # BN6: the rows were read before the loop, and each earlier
                    # game takes seconds (maps, notifications). Meanwhile this one
                    # may have been processed by another path, or its deadline
                    # pushed back; re-read it and act only on what is still due.
                    seen_phase = getattr(game, 'phase_code', None)
                    if not _deadline_still_due(int(game_id_val), seen_phase, now):
                        scheduler_logger.info(
                            "Game %s changed since the scheduler read it (phase or deadline); skipping.",
                            game_id_str,
                        )
                        continue
                    unseated = unseated_powers(game_id_str, int(game_id_val))
                    if unseated:
                        skip_deadline_for_empty_seats(
                            game_id_str, int(game_id_val), unseated, deadline, seen_phase
                        )
                        continue
                    scheduler_logger.warning(f"Missed or due deadline detected for game {game_id_val} (deadline was {deadline}, now {now}). Processing turn immediately.")
                    # Process the turn. GameRepo.save_state re-checks, on the
                    # row it locks, both the phase (another worker or a manual
                    # process got there first) and the deadline seen due above
                    # (EF3: a player extended or cleared it since). Either
                    # mismatch raises StaleGameError and nothing is written. The
                    # check above is a separate read, so only that locked check
                    # is a guard; an asyncio.Lock would not reach a second worker.
                    prev_view = game_service.view(game_id_str)
                    prev_phase_code = prev_view["phase"] if prev_view else None
                    try:
                        # The phase whose deadline fell due, not whatever phase
                        # is stored by the time process_turn loads it.
                        result = game_service.process_turn(
                            game_id_str, expected_phase_code=seen_phase, expected_deadline=deadline
                        )
                    except DeadlineChangedError:
                        scheduler_logger.info(
                            "Game %s's deadline changed while the scheduler processed it; leaving the turn.",
                            game_id_str,
                        )
                        continue
                    except StaleGameError:
                        scheduler_logger.warning(
                            "PROCESS_TURN for game %s already processed concurrently, skipping.",
                            game_id_str,
                        )
                        # The other path owns the new phase and has already
                        # armed (or cleared) its deadline; writing one here
                        # would overwrite it.
                        continue
                    except GameOverError:
                        # A draw (or concession) ended the game after the due
                        # check; that path has settled it. Expected, not an error.
                        scheduler_logger.info("Game %s ended while the scheduler processed it; skipping.", game_id_str)
                        continue
                    except Exception:  # noqa: BLE001 -- boundary: one failing game must not stop the others' deadlines
                        scheduler_logger.exception("Failed to process turn for game %s", game_id_str)
                    else:
                        after_turn_processed(
                            game_id_str,
                            int(game_id_val),
                            prev_phase_code=prev_phase_code,
                            trigger="deadline",
                            had_deadline=bool(result.get("deadline_spent")),
                        )
                        # The new phase may already be complete (only dummies
                        # retreat or build); with auto-process on it runs now,
                        # not never -- the deadline that would have forced it
                        # was just spent.
                        maybe_auto_process(game_id_str)
                        continue
                    # Processing failed: the deadline is still spent (Track N),
                    # so the scheduler does not retry it every tick; a weekly
                    # schedule tries again at its next slot. Only the deadline
                    # that fell due is spent: one a player set meanwhile stays.
                    db_service.replace_game_deadline_if_unchanged(
                        int(game_id_val), deadline, seen_phase, scheduled_deadline(game_id_str)
                    )
    except Exception:  # noqa: BLE001 -- boundary: scheduler loop must survive one bad iteration
        scheduler_logger.exception("Error processing deadlines")


def check_and_send_reminders(now: datetime) -> None:
    """Send a one-time 10-minute-to-deadline reminder for every active game whose
    deadline is due within the next 10 minutes and hasn't already had one sent
    (``games.reminded_deadline``). ``DatabaseService.claim_deadline_reminder``
    records it with a conditional UPDATE before sending, so a restart or a
    second uvicorn worker inside the window does not send it again.

    Split out from ``deadline_scheduler`` so it's callable directly -- both by the
    scheduler's own loop and by tests, which would otherwise have no way to
    exercise the reminder branch without sleeping through most of the 10-minute
    window in real time.
    """
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        now = now.replace(tzinfo=pytz.UTC)
    try:
        games = db_service.get_games_with_deadlines_and_active_status()
        for game in games:
            deadline = getattr(game, 'deadline', None)  # type: ignore
            game_id_val = getattr(game, 'id', None)  # type: ignore
            if game_id_val is None:
                continue  # skip games with no id
            if deadline is not None:
                # deadlines are stored as naive UTC (see
                # DatabaseService.update_game_deadline) -- reinterpret as UTC.
                if deadline.tzinfo is None or deadline.tzinfo.utcoffset(deadline) is None:
                    deadline = deadline.replace(tzinfo=pytz.UTC)
                # Send reminder 10 minutes before deadline
                if deadline - now <= timedelta(minutes=10) and deadline > now:
                    gid = getattr(game, "game_id", None) or game_id_val
                    # The turn cannot process while a seat is empty: no reminder, and
                    # the claim stays unspent for the seat that fills inside the window.
                    if unseated_powers(str(gid), int(game_id_val)):
                        continue
                    if db_service.claim_deadline_reminder(int(game_id_val), deadline):
                        _send_deadline_reminder(str(gid), int(game_id_val), deadline - now)
                        scheduler_logger.info(f"Sent 10-minute reminder for game {game_id_val} (deadline: {deadline})")
    except Exception:  # noqa: BLE001 -- boundary: scheduler loop must survive one bad iteration
        scheduler_logger.exception("Error sending deadline reminders")


def _send_deadline_reminder(game_id: str, numeric_game_id: int, left: timedelta) -> None:
    """The deadline reminder (BS4): to the players of powers still owing orders
    only, naming the phase and the minutes really left (rounded, at least 1). A
    power that ordered only part of what it must (``incomplete``: a unit left
    without an order holds, a retreat left out disbands, a build left out is
    waived) is reminded too, in words that say so. When every power has ordered
    in full there is nothing to remind anyone of."""
    status = game_service.orders_status(game_id)
    if status is None or not (status["missing"] or status["incomplete"]):
        return
    missing = set(status["missing"])
    incomplete = set(status["incomplete"])
    label = phase_label(status["phase"])
    minutes = max(1, round(left.total_seconds() / 60))
    unit = "minute" if minutes == 1 else "minutes"
    text = f"Reminder: orders for {label} in game {game_id} are due in {minutes} {unit}."
    partial_text = text + " Your orders are not complete yet: a unit left without an order holds."
    if status["phase"].endswith("R"):
        partial_text = text + " Your orders are not complete yet: a retreat left out disbands the unit."
    elif status["phase"].endswith("A"):
        partial_text = text + " Your orders are not complete yet: an adjustment left out is decided for you."
    for telegram_id, powers in db_service.get_player_powers_by_telegram_id(numeric_game_id).items():
        if missing & set(powers):
            notify_user(telegram_id, text, game_buttons(game_id))
        elif incomplete & set(powers):
            notify_user(telegram_id, partial_text, game_buttons(game_id))
    waiting: list[str] = []
    if missing:
        waiting.append(f"still to come: {', '.join(power_label(game_id, p) for p in sorted(missing))}")
    if incomplete:
        waiting.append(f"partly ordered: {', '.join(power_label(game_id, p) for p in sorted(incomplete))}")
    post_to_game_group(
        game_id,
        f"⏰ Game {game_id}: orders for {label} are due in {minutes} {unit}"
        f" ({'; '.join(waiting)}). Orders go to me in private.",
        GroupPost.ROUTINE,
        dm_start=f"orders_{game_id}",
    )


# The scheduler loop runs every 30 s; housekeeping every 120th tick (~1 h).
_HOUSEKEEPING_EVERY_TICKS = 120


def run_housekeeping() -> None:
    """Purge delivered outbox rows and expired idempotency keys.

    Both tables only ever grow otherwise. Split out so it can be called
    directly by tests; failures are logged, never raised, because a purge is
    never worth a scheduler crash.
    """
    try:
        purged_outbox = db_service.purge_delivered_bot_notifications()
        purged_keys = db_service.purge_idempotency_keys()
        if purged_outbox or purged_keys:
            scheduler_logger.info(
                "Housekeeping: purged %d delivered notifications, %d idempotency keys",
                purged_outbox, purged_keys,
            )
    except Exception:  # noqa: BLE001 -- boundary: a purge is never worth a scheduler crash
        scheduler_logger.exception("Housekeeping failed")


async def deadline_scheduler() -> None:
    """
    Background task that checks all games with deadlines every 30 seconds.
    If a game's deadline has passed, processes the turn and clears the deadline.
    Sends reminders 10 minutes before deadline and notifies players after turn processing.
    Also expires any deadline-change proposal whose own vote window has passed
    without a majority. On startup, immediately process any missed deadlines.
    Roughly hourly it also runs ``run_housekeeping``.
    """
    # The work is synchronous -- database round trips, adjudication, map
    # rendering for the group posts -- so it runs on a worker thread. Called
    # inline it held the event loop for the whole tick, and every request to the
    # API (and every DAIDE client) waited on a turn being processed.
    # ``_notify_daide_processed`` hands DAIDE news back to ``main_loop`` from
    # there, as it does for the sync routes.
    # On startup: process any missed deadlines immediately
    await asyncio.to_thread(_scheduler_tick, datetime.now(timezone.utc), startup=True)
    tick = 0
    # Main loop
    while True:
        await asyncio.sleep(30)  # Check every 30 seconds
        tick += 1
        await asyncio.to_thread(
            _scheduler_tick,
            datetime.now(timezone.utc),
            housekeeping=tick % _HOUSEKEEPING_EVERY_TICKS == 0,
        )


def _scheduler_tick(now: datetime, *, startup: bool = False, housekeeping: bool = False) -> None:
    """One pass of ``deadline_scheduler``'s work. At startup: missed deadlines and
    expired proposals only (a reminder for a deadline already past is noise)."""
    process_due_deadlines(now)
    if not startup:
        check_and_send_reminders(now)
    expire_deadline_proposals(now)
    if housekeeping:
        run_housekeeping()



_PHASE_CODE_RE = re.compile(r"^[SFW]\d{4}[MRA]$", re.ASCII)


def resolve_turn(row: Any, turn: str) -> int:
    """A turn number from a path segment that is a number (``3``) or a phase
    code (``S1901M``, as every message shows): the turn whose board began that
    phase. 400 for anything else, 404 for a phase the game has not reached."""
    text = turn.strip()
    if text.isascii() and text.isdigit():  # not "²", which int() refuses
        return int(text)
    code = text.upper()
    if not _PHASE_CODE_RE.match(code):
        raise HTTPException(
            status_code=400,
            detail=f"{turn!r} is not a turn: give a turn number (3) or a phase code (S1901M).",
        )
    snapshot = db_service.get_latest_game_snapshot_by_game_id_and_phase_code(int(row.id), code)
    if snapshot is not None:
        return int(snapshot.turn_number)
    if code == game_service.opening_snapshot()["phase_code"]:
        return 0
    raise HTTPException(status_code=404, detail=f"No board recorded for phase {code}.")
