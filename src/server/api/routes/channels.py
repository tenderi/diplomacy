"""
Channel management API routes.

This module handles Telegram channel integration for games:
- Linking/unlinking games to channels
- Channel settings management
- Automated content posting to channels
"""
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from typing import Any, Dict, Literal, Optional

from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from persistence.database_service import ChannelTakenError

from .messages import check_message_text, text_length
from .auth import get_current_user_optional, http_bearer, require_bot_secret
from ..shared import (
    BOT_USERNAME, db_service, game_service, is_admin_token, is_bot_secret, logger, notify_players, phase_label,
    player_rows, require_game_running, require_not_eliminated,
)
from ...response_cache import invalidate_cache

_ALL_POWERS = {"AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"}


def _board_history(game_id: str) -> list[Dict[str, Any]]:
    """The game's boards, oldest first, for the timeline (empty if the game is unknown)."""
    row = db_service.get_game_by_game_id(str(game_id))
    return db_service.get_game_board_trail(int(row.id)) if row is not None else []


def ended_phase_label(game_id: str) -> Optional[str]:
    """``"Fall 1903 movement"`` for a finished game, ``None`` while it is played.

    A draw or a last-standing end keeps the phase the game was in. A solo victory comes
    out of a processed turn, after which the board has already moved on (to the Winter
    adjustment), so the phase the game ended in is the last one adjudicated."""
    ending = game_service.ending(game_id)
    if ending is None:
        return None
    code = str(game_service.view(game_id)["phase"])
    if ending["how"] == "solo":
        history = game_service.resolution_history(game_id)
        if history:
            code = str(history[max(history, key=int)].get("phase") or code)
    return phase_label(code)


def _legacy_state_dict(game_id: str) -> Optional[Dict[str, Any]]:
    """Build the channel-posting game_state dict from the new engine's view.

    It goes to a group, so it says only *whether* each power has submitted
    (as ``/orders_status`` does), never the orders themselves.
    """
    v = game_service.view(game_id)
    pending = game_service.pending_orders_view(game_id)
    status = game_service.orders_status(game_id)
    if v is None or pending is None or status is None:
        return None
    out = game_service.out_powers(game_id)  # also once the game has ended
    sc_by_power: Dict[str, list] = {p: [] for p in _ALL_POWERS}
    for prov, owner in v["ownership"].items():
        sc_by_power.setdefault(owner, []).append(prov)
    units_by_power: Dict[str, list] = {p: [] for p in _ALL_POWERS}
    for p, us in v.get("units_by_power", {}).items():
        units_by_power[p] = [
            {"unit_type": u["kind"], "province": u["location"].split("/")[0],
             "is_dislodged": False, "dislodged_by": None}
            for u in us
        ]
    def order_status(p: str) -> str:
        """Where ``p`` stands this phase, from ``orders_status`` (submitted / missing /
        nothing_to_do) plus ``eliminated`` for a power that is out (conceded included)."""
        if p in out:
            return "eliminated"
        if p in status["submitted"]:
            return "submitted"
        return "missing" if p in status["missing"] else "nothing_to_do"

    return {
        "game_id": game_id,
        "ended_phase": ended_phase_label(game_id),
        "current_year": v["year"],
        "current_season": str(v["season"]).capitalize(),
        "current_phase": str(v["phase_type"]).capitalize(),
        "phase_code": v["phase"],
        "supply_centers": sc_by_power,
        "units": units_by_power,
        "powers": {
            p: {
                "is_eliminated": p in out,
                "order_status": order_status(p),
                "controlled_supply_centers": sc_by_power.get(p, []),
                "orders_submitted": bool(pending.get(p)),
                "is_active": True,
            }
            for p in _ALL_POWERS
        },
    }

router = APIRouter()


GROUP_PLAYERS_ONLY = "Only a player in this game can change its Telegram group"


def _is_seated(game_id: str, user: Any) -> bool:
    """Does ``user`` (a user row, or ``None``) hold a seat in ``game_id``?"""
    row = db_service.get_game_by_game_id(game_id)
    if user is None or row is None:
        return False
    return db_service.get_player_by_game_id_and_user_id(game_id=int(row.id), user_id=int(user.id)) is not None


def require_game_player_or_bot(
    game_id: str,
    telegram_id: Optional[str] = Query(None),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
) -> None:
    """Who may read a game's Telegram group, unlink it, change its settings or
    post into it: a player of the game, or an admin. A web player proves it with
    their login; the bot proves it by naming the Telegram user it acts for in the
    ``telegram_id`` query parameter, and that user must hold a seat. The bot
    secret alone is not enough: it proves the caller is the bot, not that the
    person typing ``/channel_settings`` plays the game. Linking is stricter
    (``require_bot_or_admin``); the bot's own lookups that act for nobody use
    ``GET /games/{id}/channel/group``.
    """
    if is_admin_token(x_admin_token):
        return
    if is_bot_secret(x_bot_secret):
        user = db_service.get_user_by_telegram_id(telegram_id) if telegram_id else None
    else:
        user = get_current_user_optional(credentials)
    if not _is_seated(game_id, user):
        raise HTTPException(status_code=403, detail=GROUP_PLAYERS_ONLY)


def require_broadcast_caller(
    game_id: str,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
) -> None:
    """A group broadcast's caller: the bot or an admin (the Telegram user the
    bot acts for is in the body's ``telegram_id`` and ``_broadcast_power``
    checks their seat), or a web player of the game."""
    if is_bot_secret(x_bot_secret) or is_admin_token(x_admin_token):
        return
    if not _is_seated(game_id, get_current_user_optional(credentials)):
        raise HTTPException(status_code=403, detail=GROUP_PLAYERS_ONLY)


# Telegram's own limit on one message, in UTF-16 code units.
TELEGRAM_MAX_LENGTH = 4096


# --- Request Models ---
class LinkChannelRequest(BaseModel):
    channel_id: str
    channel_name: Optional[str] = None
    settings: Optional[Dict[str, Any]] = None
    # The Telegram user the bot acts for: a player of the game the group
    # belongs to may move the group's link to this game.
    telegram_id: Optional[str] = None


class ChannelSettingsRequest(BaseModel):
    auto_post_maps: Optional[bool] = None
    auto_post_broadcasts: Optional[bool] = None
    auto_post_notifications: Optional[bool] = None
    notification_level: Optional[Literal["all", "important", "none"]] = None


class BroadcastMessageRequest(BaseModel):
    telegram_id: str
    message: str
    power: Optional[str] = None
    reply_to_message_id: Optional[int] = None


class CreateThreadRequest(BaseModel):
    topic: str
    phase: Optional[str] = None


def require_bot_or_admin(
    x_bot_secret: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
) -> None:
    """Who may link a game to a Telegram group: the bot, with the id of the
    group it saw the command in (``/linkgroup``, ``/newgame``, ``/start
    link_<id>``), or an admin. Not a web login, not even a player's: any chat
    id would do, so a player who knows a group's id could squat it with their
    game, and the group's own members could then neither start nor link a game
    there. The web page links a group through the bot (``startgroup``)."""
    if is_bot_secret(x_bot_secret) or is_admin_token(x_admin_token):
        return
    raise HTTPException(
        status_code=403,
        detail="A game is linked to a Telegram group from inside the group: add the bot and send /linkgroup there.",
    )


def link_or_409(
    game_id: str,
    channel_id: str,
    channel_name: Optional[str] = None,
    settings: Optional[Dict[str, Any]] = None,
    *,
    displacer_user_id: Optional[int] = None,
    any_displacer: bool = False,
) -> Optional[str]:
    """Link ``game_id`` to the group (``DatabaseService.link_game_to_channel``)
    and return the game that lost it, or raise 409 when the group belongs to a
    game ``displacer_user_id`` doesn't play. Invalidates both games' caches.
    When the game that lost the group is still being played, its players are
    told by DM (the group is otherwise cut off without a word)."""
    try:
        replaced = db_service.link_game_to_channel(
            game_id=game_id,
            channel_id=channel_id,
            channel_name=channel_name,
            settings=settings or {},
            displacer_user_id=displacer_user_id,
            any_displacer=any_displacer,
        )
    except ChannelTakenError as e:
        raise HTTPException(
            status_code=409,
            detail=f"That Telegram group already belongs to game {e.game_id}. "
            f"Only a player of game {e.game_id} can move the group to another game.",
        ) from e
    except IntegrityError as e:  # another game took the group between the lock and the write
        raise HTTPException(status_code=409, detail="The group was linked to another game just now; try again.") from e
    invalidate_cache(f"games/{game_id}")
    if replaced is not None:
        invalidate_cache(f"games/{replaced}")
        meta = game_service.meta(replaced)
        if meta is not None and meta.get("status") != "completed":
            notify_players(int(replaced), replaced_from_group_text(replaced, channel_name))
    return replaced


def replaced_from_group_text(game_id: str, channel_name: Optional[str]) -> str:
    """The DM to a game's players when another game takes its Telegram group.
    Plain text (a DM has no ``parse_mode``), so the title is not escaped."""
    group = f"group {channel_name}" if channel_name else "its Telegram group"
    return (
        f"Game {game_id} is no longer linked to {group}; its maps and reminders now come only by DM."
    )


@router.post("/games/{game_id}/channel/link", dependencies=[Depends(require_bot_or_admin)])
def link_channel_to_game(
    game_id: str,
    req: LinkChannelRequest,
    x_admin_token: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """
    Link a Telegram group to a game. **Bot or admin only** (``require_bot_or_admin``):
    the bot sends the id of the group the command was typed in, after checking
    that the Telegram user plays this game.

    This enables automated posting of maps, broadcasts, and notifications to the group.
    A group has at most one game: linking another game to it **moves** the link,
    and ``replaced_game_id`` names the game that lost it (null if none did).

    Moving a link is allowed only to a **player of the game that loses it** --
    the Telegram user the bot names in ``telegram_id`` -- or an admin; anyone
    else gets 409 (the game would otherwise drop out of its group, turn up in
    the public list and become joinable from the web).
    """
    if not game_service.exists(game_id):
        raise HTTPException(status_code=404, detail=f"Game {game_id} not found")

    actor = db_service.get_user_by_telegram_id(req.telegram_id) if req.telegram_id else None
    replaced = link_or_409(
        game_id,
        req.channel_id,
        req.channel_name,
        req.settings,
        displacer_user_id=int(actor.id) if actor is not None else None,
        any_displacer=is_admin_token(x_admin_token),
    )
    return {
        "status": "ok",
        "message": f"Game {game_id} linked to channel {req.channel_id}",
        "game_id": game_id,
        "channel_id": req.channel_id,
        "replaced_game_id": replaced,
    }


def unlinked_from_web_text(game_id: str, where: str = "on its web game page") -> str:
    """What the group is told when a player unlinks its game from outside it:
    the web page, or the bot in another chat (``where``)."""
    return (
        f"Game {game_id} was unlinked from this group {where}. This group no longer gets "
        f"its maps or deadline reminders, and the game is open for anyone to join. A player of the "
        f"game can link it again here with /linkgroup {game_id}."
    )


@router.delete("/games/{game_id}/channel/unlink", dependencies=[Depends(require_game_player_or_bot)])
def unlink_channel_from_game(
    game_id: str,
    x_bot_secret: Optional[str] = Header(None),
    notify_group: bool = Query(False, description="From the bot: the unlink was made outside the group, so tell it"),
) -> Dict[str, Any]:
    """Unlink a Telegram group from a game.

    The group is told through ``bot_outbox`` -- regardless of its
    ``auto_post_notifications`` setting, since the group is otherwise cut off
    without a word and the game becomes public -- unless the bot is the caller
    and the unlink was made in the group itself (``/unlinkgroup`` answers
    there). The bot passes ``notify_group`` when a player unlinks from another
    chat (``/unlink_channel`` in a private chat). The player is not named.
    """
    # Verify game exists
    if not game_service.exists(game_id):
        raise HTTPException(status_code=404, detail=f"Game {game_id} not found")

    info = db_service.get_game_channel_info(game_id)
    if info and (notify_group or not is_bot_secret(x_bot_secret)):
        where = "in a chat with the bot" if is_bot_secret(x_bot_secret) else "on its web game page"
        # Queued before the unlink: afterwards the game no longer knows its group.
        db_service.enqueue_bot_notification(info["channel_id"], unlinked_from_web_text(game_id, where), kind="channel_text")

    db_service.unlink_game_from_channel(game_id)
        
    # Invalidate cache
    invalidate_cache(f"games/{game_id}")
        
    return {
        "status": "ok",
        "message": f"Game {game_id} unlinked from channel",
        "game_id": game_id
    }


@router.get("/games/{game_id}/channel", dependencies=[Depends(require_game_player_or_bot)])
def get_channel_info(game_id: str) -> Dict[str, Any]:
    """The game's Telegram group, for its players (and the bot or an admin):
    ``linked`` and, when linked, ``channel_id``, ``channel_name`` (the group's
    title when the bot linked it) and ``settings``. ``bot_username`` is always
    there: the web page links an unlinked game through
    ``https://t.me/<bot_username>?startgroup=link_<game_id>``."""
    channel_info = db_service.get_game_channel_info(game_id)

    if not channel_info:
        return {
            "status": "ok",
            "linked": False,
            "bot_username": BOT_USERNAME,
            "message": f"Game {game_id} is not linked to a channel"
        }

    return {
        "status": "ok",
        "linked": True,
        "bot_username": BOT_USERNAME,
        "channel_id": channel_info.get("channel_id"),
        "channel_name": channel_info.get("channel_name"),
        "settings": channel_info.get("settings", {})
    }


@router.get("/games/{game_id}/channel/group", dependencies=[Depends(require_bot_secret)])
def get_channel_group(game_id: str) -> Dict[str, Any]:
    """Which Telegram group gates a game, for the bot's own check that acts for
    nobody yet (``games.may_join``: is the joining user a member of it?):
    ``{"linked": false}`` or ``{"linked": true, "channel_id"}``. No title and no
    settings: those are for the game's players (``GET /games/{id}/channel``)."""
    info = db_service.get_game_channel_info(game_id)
    if not info:
        return {"linked": False}
    return {"linked": True, "channel_id": info.get("channel_id")}


class MigrateChannelRequest(BaseModel):
    """The id Telegram gave a group when it became a supergroup."""
    new_chat_id: int


@router.post("/channels/{old_chat_id}/migrate", dependencies=[Depends(require_bot_secret)])
def migrate_channel(old_chat_id: int, req: MigrateChannelRequest) -> Dict[str, Any]:
    """Bot only: the group ``old_chat_id`` was upgraded to a supergroup with id
    ``new_chat_id``. Every game linked to the old id is linked to the new one, and
    the group's undelivered posts are re-addressed. Idempotent: a second call finds
    no game on the old id and answers an empty ``games`` list."""
    try:
        moved = db_service.migrate_channel(str(old_chat_id), str(req.new_chat_id))
    except IntegrityError as e:
        raise HTTPException(status_code=409, detail="The new chat id is already linked to another game.") from e
    for game_id in moved:
        invalidate_cache(f"games/{game_id}")
    return {"status": "ok", "games": moved}


@router.get("/channels/{channel_id}/game", dependencies=[Depends(require_bot_secret)])
def get_channel_game(channel_id: str) -> Dict[str, Any]:
    """The game a Telegram group belongs to (at most one), for a command typed
    in that group: ``{"linked": true, "game_id", "channel_name"}`` or
    ``{"linked": false}``. Bot only: which game a group plays is for its
    members, and only the bot knows who they are."""
    found = db_service.get_game_by_channel(channel_id)
    if found is None:
        return {"linked": False}
    return {"linked": True, **found}


@router.put("/games/{game_id}/channel/settings", dependencies=[Depends(require_game_player_or_bot)])
@router.post("/games/{game_id}/channel/settings", dependencies=[Depends(require_game_player_or_bot)])
def update_channel_settings(game_id: str, req: ChannelSettingsRequest) -> Dict[str, Any]:
    """Update channel settings for a game."""
    if not game_service.exists(game_id):
        raise HTTPException(status_code=404, detail=f"Game {game_id} not found")
    # Build settings dict from request
    settings = {}
    if req.auto_post_maps is not None:
        settings["auto_post_maps"] = req.auto_post_maps
    if req.auto_post_broadcasts is not None:
        settings["auto_post_broadcasts"] = req.auto_post_broadcasts
    if req.auto_post_notifications is not None:
        settings["auto_post_notifications"] = req.auto_post_notifications
    if req.notification_level is not None:
        settings["notification_level"] = req.notification_level
        
    # Update settings
    db_service.update_game_channel_settings(game_id, settings)
        
    # Invalidate cache
    invalidate_cache(f"games/{game_id}")
        
    return {
        "status": "ok",
        "message": f"Channel settings updated for game {game_id}",
        "settings": settings
    }


@router.post("/games/{game_id}/channel/map", dependencies=[Depends(require_game_player_or_bot)])
def post_map_to_channel(game_id: str) -> Dict[str, Any]:
    """Queue the current board for the linked group, now (the same post every
    processed turn makes on its own; see ``api.shared._post_turn_to_channel``). The bot
    fetches the image from ``payload.path`` when it sends."""
    view = game_service.view(game_id)
    if view is None:
        raise HTTPException(status_code=404, detail=f"Game {game_id} not found")
    channel_info = db_service.get_game_channel_info(game_id)
    if not channel_info:
        raise HTTPException(status_code=404, detail=f"Game {game_id} is not linked to a channel")
    channel_id = channel_info.get("channel_id")
    ended = ended_phase_label(game_id)
    caption = (f"ended in {ended}: the final board" if ended
               else f"{phase_label(view['phase'])}: the board now")
    outbox_id = db_service.enqueue_bot_notification(
        channel_id,
        f"🗺️ Game {game_id} · {caption}",
        kind="channel_map",
        payload={"game_id": game_id, "path": f"/games/{game_id}/map"},
    )
    return {
        "status": "queued",
        "message": f"Map queued for channel {channel_id}",
        "channel_id": channel_id,
        "outbox_id": outbox_id,
    }


def _broadcast_power(
    game_id: str,
    req: BroadcastMessageRequest,
    credentials: Optional[HTTPAuthorizationCredentials],
    x_bot_secret: Optional[str],
    x_admin_token: Optional[str],
) -> Optional[str]:
    """The power a group broadcast is posted as, or ``None`` for a public one.

    A web user posts as their own seat, whatever the body says: ``req.power``
    is the client's claim, and trusting it let a seated user post as another
    power, or (with ``power: null``) as a public broadcast after conceding. The
    bot or an admin may name a power, but only the one held by the Telegram user
    it acts for (``req.telegram_id``), and the bot acts only for a player: a
    Telegram user without a seat is refused. Only an admin posts a public
    broadcast without one. Either way, a power that has left the
    game no longer speaks for it (BL2): its player cannot post at all.
    """
    row = db_service.get_game_by_game_id(game_id)
    if row is None:  # pragma: no cover -- the linked-channel lookup 404s first
        raise HTTPException(status_code=404, detail="Game not found")
    trusted = is_bot_secret(x_bot_secret) or is_admin_token(x_admin_token)
    user = None if trusted else get_current_user_optional(credentials)
    if user is None:
        user = db_service.get_user_by_telegram_id(req.telegram_id)
    seat = (
        db_service.get_player_by_game_id_and_user_id(game_id=int(row.id), user_id=int(user.id))
        if user is not None else None
    )
    if seat is None and not is_admin_token(x_admin_token):
        # The bot acts for a Telegram user, who must play the game; only an
        # admin posts a public broadcast without a seat.
        raise HTTPException(status_code=403, detail=GROUP_PLAYERS_ONLY)
    own = str(seat.power_name).upper() if seat is not None else None
    if req.power and req.power.upper() != own:
        raise HTTPException(status_code=403, detail=f"You do not hold {req.power.upper()} in game {game_id}")
    if own is not None:
        require_not_eliminated(game_id, own, "it can no longer send messages")
    return own if (req.power or not trusted) else None


@router.post("/games/{game_id}/channel/broadcast", dependencies=[Depends(require_broadcast_caller)])
def post_broadcast_to_channel(
    game_id: str,
    req: BroadcastMessageRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Queue a broadcast message for the linked channel, with optional threading.

    Queued onto ``bot_outbox``, not posted synchronously -- see
    ``api.shared._post_turn_to_channel``'s docstring for why every channel
    post goes through there now instead of calling ``telegram_bot.channels``
    directly (it only has a live ``Bot`` instance inside the bot's own
    container). No ``message_id`` comes back; the send happens on the bot's
    next poll.
    """
    from ...telegram_bot.utils import escape_markdown

    channel_info = db_service.get_game_channel_info(game_id)
    if not channel_info:
        raise HTTPException(status_code=404, detail=f"Game {game_id} is not linked to a channel")
    channel_id = channel_info.get("channel_id")
    power = _broadcast_power(game_id, req, credentials, x_bot_secret, x_admin_token)
    require_game_running(game_id)
    check_message_text(req.message)

    # req.message is free text a caller supplied -- escape it before
    # folding it into a Markdown-formatted post, or an unescaped
    # `_`/`*`/`` ` ``/`[` in it 400s the whole send.
    safe_message = escape_markdown(req.message)
    if power:
        formatted = f"📢 *{power}* → All Powers\n\n{safe_message}"
    else:
        formatted = f"📢 *PUBLIC BROADCAST*\n\n{safe_message}"
    # Escaping can double the text (every `_` gains a backslash), so the final
    # post is checked against Telegram's own limit as well.
    if text_length(formatted) > TELEGRAM_MAX_LENGTH:
        raise HTTPException(
            status_code=400,
            detail="A broadcast with this many Markdown characters (_ * ` [) is too long to post; shorten it.",
        )

    outbox_id = db_service.enqueue_bot_notification(
        channel_id, formatted, kind="channel_text",
        payload={"parse_mode": "Markdown", "reply_to_message_id": req.reply_to_message_id},
    )

    return {
        "status": "queued",
        "message": f"Broadcast queued for channel {channel_id}",
        "channel_id": channel_id,
        "outbox_id": outbox_id,
    }


@router.post("/games/{game_id}/channel/thread", dependencies=[Depends(require_game_player_or_bot)])
def create_discussion_thread_endpoint(game_id: str, req: CreateThreadRequest) -> Dict[str, Any]:
    """Queue creation of a discussion thread (forum topic) for the linked channel.

    Queued, like every other channel post (see ``/channel/broadcast``'s
    docstring) -- and unlike the others, genuinely fire-and-forget rather than
    just decoupled: creating a forum topic only makes sense from inside the
    bot's own process (nothing here has a ``Bot`` instance to call
    ``create_forum_topic`` on even synchronously), and nothing downstream
    reads a thread id back yet, so none is returned. If a future caller needs
    one, that's a bot-to-server report-back this route doesn't have.
    """
    channel_info = db_service.get_game_channel_info(game_id)
    if not channel_info:
        raise HTTPException(status_code=404, detail=f"Game {game_id} is not linked to a channel")
    channel_id = channel_info.get("channel_id")

    title = f"{req.topic} - {req.phase}" if req.phase else req.topic
    outbox_id = db_service.enqueue_bot_notification(
        channel_id, title, kind="channel_create_thread",
    )

    return {
        "status": "queued",
        "message": f"Discussion thread queued for channel {channel_id}",
        "channel_id": channel_id,
        "outbox_id": outbox_id,
    }


@router.get("/games/{game_id}/channel/timeline", dependencies=[Depends(require_game_player_or_bot)])
def get_timeline(game_id: str) -> Dict[str, Any]:
    """Get historical timeline for the game."""
    from ...telegram_bot.channels import format_historical_timeline

    game_state_dict = _legacy_state_dict(game_id)
    if game_state_dict is None:
        raise HTTPException(status_code=404, detail=f"Game {game_id} not found")

    # Format timeline
    timeline_text = format_historical_timeline(game_state_dict, _board_history(game_id))
        
    return {
        "status": "ok",
        "timeline": timeline_text
    }


@router.post("/games/{game_id}/channel/timeline", dependencies=[Depends(require_game_player_or_bot)])
def post_timeline_update(game_id: str) -> Dict[str, Any]:
    """Queue a timeline update for the linked channel. See ``/channel/broadcast``'s
    docstring for why this queues onto ``bot_outbox`` rather than posting inline."""
    from ...telegram_bot.channels import format_historical_timeline

    channel_info = db_service.get_game_channel_info(game_id)
    if not channel_info:
        raise HTTPException(status_code=404, detail=f"Game {game_id} is not linked to a channel")
    channel_id = channel_info.get("channel_id")

    game_state_dict = _legacy_state_dict(game_id)
    if game_state_dict is None:
        raise HTTPException(status_code=404, detail=f"Game {game_id} not found")

    formatted = format_historical_timeline(game_state_dict, _board_history(game_id))
    outbox_id = db_service.enqueue_bot_notification(
        channel_id, formatted, kind="channel_text", payload={"parse_mode": "Markdown"},
    )

    return {
        "status": "queued",
        "message": f"Timeline update queued for channel {channel_id}",
        "channel_id": channel_id,
        "outbox_id": outbox_id,
    }


@router.post("/games/{game_id}/channel/dashboard", dependencies=[Depends(require_game_player_or_bot)])
def post_player_dashboard(game_id: str) -> Dict[str, Any]:
    """Queue the player status dashboard for the linked channel. See
    ``/channel/broadcast``'s docstring for why this queues onto ``bot_outbox``
    rather than posting inline."""
    from ...telegram_bot.channels import format_player_dashboard

    channel_info = db_service.get_game_channel_info(game_id)
    if not channel_info:
        raise HTTPException(status_code=404, detail=f"Game {game_id} is not linked to a channel")
    channel_id = channel_info.get("channel_id")

    game_state_dict = _legacy_state_dict(game_id)
    if game_state_dict is None:
        raise HTTPException(status_code=404, detail=f"Game {game_id} not found")

    players_data = None
    try:
        row = db_service.get_game_by_game_id(game_id)
        # Names (public games only) ride along with each power.
        players_data = player_rows(row) if row else []
    except SQLAlchemyError as e:
        logger.warning(f"Could not get players data for dashboard: {e}")

    formatted = format_player_dashboard(game_state_dict, players_data)
    outbox_id = db_service.enqueue_bot_notification(
        channel_id, formatted, kind="channel_text", payload={"parse_mode": "Markdown"},
    )

    return {
        "status": "queued",
        "message": f"Player dashboard queued for channel {channel_id}",
        "channel_id": channel_id,
        "outbox_id": outbox_id,
    }


# --- Analytics Endpoints ---