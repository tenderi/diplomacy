"""
Messaging commands for the Telegram bot.
"""
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import requests

from telegram import Update
from telegram.ext import ContextTypes

from .api_client import ApiUnreachableError, api_get, api_post_reliable, queued_reply
from .utils import ended_refusal, game_over_note
from .game_context import GameContextError, fetch_user_games, resolve_game_and_power

logger = logging.getLogger("diplomacy.telegram_bot.messages")


def _target_game(user_id: str, args: list[str]) -> tuple[str, list[str]]:
    """The game a /message or /broadcast is for, and the arguments after it.

    A leading argument that is the id of one of the player's games is the game;
    otherwise the current game (``resolve_game_and_power``). A message starting
    with a number that happens to be one of your game ids is read as that game.

    **With the server unreachable** and no cached game list, a leading number is
    taken as the game id unchecked, so the message still reaches the durable
    queue (Track J: a player write is never lost); the server checks
    membership when the queued message is delivered. Raises
    ``GameContextError`` or ``ApiUnreachableError``.
    """
    try:
        mine = {str(g["game_id"]) for g in fetch_user_games(user_id)}
    except ApiUnreachableError:
        if args and args[0].isdigit():
            return args[0], args[1:]
        raise
    if args and args[0] in mine:
        game_id, _power = resolve_game_and_power(user_id, args[0])
        return game_id, args[1:]
    game_id, _power = resolve_game_and_power(user_id, None)
    return game_id, args


def send_diplomatic_message(
    user_id: str, chat_id: int, game_id: str, recipient_power: Optional[str], text: str,
    anonymous: bool = False,
) -> str:
    """Send ``text`` to ``recipient_power`` in ``game_id`` (``None``: to everyone;
    with ``anonymous``, to everyone as a rumour that names nobody).
    Returns the reply for the sender. Shared by /message, /broadcast, /rumour
    and the game menu's Messages screen."""
    if anonymous:
        endpoint, body = f"/games/{game_id}/broadcast", {"telegram_id": user_id, "text": text, "anonymous": True}
        what = f"rumour in game {game_id}"
        done = f"🕵️ Rumour spread in game {game_id}: nobody is told it came from you. {_excerpt(text)}"
    elif recipient_power:
        endpoint, body = f"/games/{game_id}/message", {
            "telegram_id": user_id, "recipient_power": recipient_power, "text": text,
        }
        what, done = f"message to {recipient_power} in game {game_id}", f"Message sent to {recipient_power} in game {game_id}: {_excerpt(text)}"
    else:
        endpoint, body = f"/games/{game_id}/broadcast", {"telegram_id": user_id, "text": text}
        what, done = f"broadcast in game {game_id}", f"Broadcast sent in game {game_id}: {_excerpt(text)}"
    # Reliable: the message is written to the durable outbox before the
    # attempt, so an unreachable server queues it rather than losing it.
    outcome = api_post_reliable(endpoint, body, chat_id=chat_id, description=f"{what}: {_excerpt(text)}")
    if outcome.status == "delivered":
        return done
    if outcome.status == "queued":
        return queued_reply(outcome)
    kind = "Rumour" if anonymous else "Message" if recipient_power else "Broadcast"
    if ended_refusal(outcome.error):
        return f"{game_over_note(game_id)} Messages can no longer be sent, so your {kind.lower()} was not sent."
    return f"{kind} error: {outcome.error}"


async def message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/message [game_id] <power> <text> -- a private message to one power."""
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Message failed: No user context.")
        return
    user_id = str(user.id)
    try:
        game_id, rest = _target_game(user_id, context.args or [])
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except ApiUnreachableError as e:  # no cached game list, and no game id given
        await update.message.reply_text(str(e))
        return
    if len(rest) < 2:
        await update.message.reply_text(
            "Usage: /message [game_id] <power> <text>\n\n"
            "Or write from the game menu: /game, then 💬 Messages."
        )
        return
    await update.message.reply_text(
        send_diplomatic_message(user_id, user.id, game_id, rest[0].upper(), " ".join(rest[1:]))
    )


async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/broadcast [game_id] <text> -- a message to every player in the game."""
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Broadcast failed: No user context.")
        return
    user_id = str(user.id)
    try:
        game_id, rest = _target_game(user_id, context.args or [])
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except ApiUnreachableError as e:  # no cached game list, and no game id given
        await update.message.reply_text(str(e))
        return
    if not rest:
        await update.message.reply_text("Usage: /broadcast [game_id] <text>")
        return
    await update.message.reply_text(send_diplomatic_message(user_id, user.id, game_id, None, " ".join(rest)))


async def rumour(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/rumour [game_id] <text> (or /rumor) -- an anonymous broadcast: every
    player, and the game's linked group, read it without a sender."""
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Rumour failed: No user context.")
        return
    user_id = str(user.id)
    try:
        game_id, rest = _target_game(user_id, context.args or [])
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except ApiUnreachableError as e:  # no cached game list, and no game id given
        await update.message.reply_text(str(e))
        return
    if not rest:
        await update.message.reply_text(
            "Usage: /rumour [game_id] <text>\n\n"
            "Every player (and the game's group) reads it, and nobody is told who sent it."
        )
        return
    await update.message.reply_text(
        send_diplomatic_message(user_id, user.id, game_id, None, " ".join(rest), anonymous=True)
    )


def _excerpt(text: str, limit: int = 60) -> str:
    """A short quote of the message for queue listings and delivery reports."""
    text = " ".join(text.split())
    return f'"{text}"' if len(text) <= limit else f'"{text[: limit - 1]}…"'


def _sender_label(message: Dict[str, Any]) -> str:
    """Who sent ``message``: its ``sender_power``, with ``sender_name`` beside
    it when the game is public (an anonymous game sends no name). A rumour is
    ``🕵️ Rumour``; the server names its sender only to the sender, whose own
    rumours read ``🕵️ Rumour (you, FRANCE)``, as on the web."""
    if message.get("anonymous"):
        power = message.get("sender_power")
        return f"🕵️ Rumour (you, {power})" if power else "🕵️ Rumour"
    power = message.get("sender_power") or "Unknown"
    name = message.get("sender_name")
    return f"{power} ({name})" if name else power


async def messages(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/messages [game_id] -- the game's messages you can see, with senders."""
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Could not retrieve messages: No user context.")
        return
    user_id = str(user.id)
    args = context.args or []
    try:
        game_id, _power = resolve_game_and_power(user_id, args[0] if args else None)
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    await update.message.reply_text(recent_messages_text(game_id, user_id))


def recent_messages_text(game_id: str, user_id: str, limit: Optional[int] = None) -> str:
    """The messages ``user_id`` can see in ``game_id`` (the last ``limit``), with
    sender attribution.

    Diplomacy is all about negotiation, so knowing *who* sent a message
    matters -- ``[ts] To FRANCE: ...`` alone doesn't say who sent it. Each
    line reads ``[5 Oct 14:03] GERMANY -> FRANCE: ...``, or ``GERMANY (Anna) ->
    ...`` in a public game (``_sender_label``). The heading says once that the
    times are UTC (``_short_time``).
    """
    try:
        result = api_get(f"/games/{game_id}/messages", telegram_id=user_id)
    except requests.RequestException as e:
        return f"Error retrieving messages: {e}"
    messages_list = result.get("messages", [])
    if not messages_list:
        return f"No messages in game {game_id} yet."
    if limit is not None:
        messages_list = messages_list[-limit:]
    entries = [
        f"[{_short_time(m['timestamp'])}] {_sender_label(m)} -> {m['recipient_power'] or 'ALL'}: {m['text']}"
        for m in messages_list
    ]
    # One Telegram message holds 4096 UTF-16 units. Keep the newest messages
    # that fit, whole, and say how many older ones were left out. A single
    # message is capped at 3500 by the API, so the newest always fits.
    kept: list[str] = []
    heading = f"Messages for game {game_id} (times in UTC):"
    used = _utf16_len(heading) + _utf16_len(_OLDER_NOTE.format(n=len(entries)))
    for entry in reversed(entries):
        used += _utf16_len(entry) + 1
        if kept and used > _LOG_BUDGET:
            break
        kept.append(entry)
    kept.reverse()
    lines = [heading]
    if len(kept) < len(entries):
        lines.append(_OLDER_NOTE.format(n=len(entries) - len(kept)))
    return "\n".join(lines + kept)


# Under Telegram's 4096 so a caller may add a line or two.
_LOG_BUDGET = 3900
_OLDER_NOTE = "({n} older not shown)"


def _short_time(timestamp: Any) -> str:
    """``"2026-10-05T14:03:27.512"`` -> ``"5 Oct 14:03"``, in UTC.

    The API sends naive UTC (``utcnow_naive``); an aware value is converted to
    UTC. Anything that does not parse is shown as it came."""
    try:
        when = datetime.fromisoformat(str(timestamp))
    except ValueError:
        return str(timestamp)
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc)
    return f"{when.day} {when:%b %H:%M}"


def _utf16_len(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units)."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2
