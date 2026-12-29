"""The bot's two background loops, and the ``/queue`` command.

This module used to be a FastAPI app on port 8081 that the API ``POST``ed
player notifications at. That worked only because both processes shared one
host; across the VPS/home split of v2.7.68-v2.7.84 it would have lost every
DM sent while the tunnel was down, and it made the bot the one component that needed an inbound
port. It is gone. Nothing listens here any more. Instead:

**Notification loop** (server -> player). The bot long-polls the API for
undelivered rows (``GET /bot/outbox?wait=NOTIFY_WAIT_SECONDS``: the API answers
as soon as a row is committed, or with ``[]`` when the wait runs out), sends
each to its Telegram chat, and acks the ones Telegram accepted
(``POST /bot/outbox/ack``). Then it polls again at once -- unless the poll
handed over nothing in less than ``NOTIFY_POLL_SECONDS``, in which case it
sleeps out the rest of that: an API that does not know ``wait`` (an older
one, mid-deploy), is unreachable, or a Telegram that refuses, must not turn
the loop into a busy spin.
The server commits every notification to Postgres first, so an API or bot
outage of any length only delays them; when both are up, one poll drains the
backlog in order. A notification delivered noticeably late is prefixed with
the time it was created so the player can tell.

**Replay loop** (player -> server). Every ``OUTBOX_POLL_SECONDS`` the bot
retries whatever is in its own durable queue (``outbox.py``) -- orders and
messages that could not be delivered when the player sent them -- and DMs
each player the result of each entry that finished: what was delivered (with
the original send time) or why the server refused it.

Both loops touch ``HEARTBEAT_PATH`` on every tick; the container healthcheck
watches that file's age.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import Application, ContextTypes

from .api_client import (
    MAX_SERVER_ERRORS, ApiUnreachableError, DeliveryResult, api_get, api_get_bytes, api_post,
    drain_outbox_once,
)
from .outbox import get_outbox
from .utils import ended_refusal

logger = logging.getLogger("diplomacy.telegram_bot.notifications")

# The shortest notification-loop cycle when a poll delivered nothing.
NOTIFY_POLL_SECONDS = float(os.environ.get("DIPLOMACY_NOTIFY_POLL_SECONDS", "3"))
# How long the API may hold a poll open. Well under the healthcheck's 120 s
# heartbeat staleness (docker/bot.Dockerfile), which each cycle refreshes.
NOTIFY_WAIT_SECONDS = float(os.environ.get("DIPLOMACY_NOTIFY_WAIT_SECONDS", "25"))
# The HTTP timeout of a long-poll: the wait plus room for the API to answer.
NOTIFY_HTTP_TIMEOUT = NOTIFY_WAIT_SECONDS + 10
OUTBOX_POLL_SECONDS = float(os.environ.get("DIPLOMACY_OUTBOX_POLL_SECONDS", "5"))
HEARTBEAT_PATH = Path(os.environ.get("DIPLOMACY_BOT_HEARTBEAT", "/tmp/diplomacy-bot-heartbeat"))  # nosec B108
# A notification older than this when delivered gets its creation time prefixed.
LATE_THRESHOLD = timedelta(seconds=90)
# Telegram permanently rejects these (chat gone, bot blocked); do not retry.
# Telegram's file_id for each turn map already uploaded, by API path: one phase's
# images go to a group and may go to several chats, and a file_id saves the later
# uploads (and the API fetch). Bounded, oldest entry out first; lost on restart,
# which just costs one more upload.
_PHOTO_FILE_ID_LIMIT = 64
_photo_file_ids: dict[str, str] = {}


def _remember_photo(path: str, message: Any) -> None:
    photos = getattr(message, "photo", None)
    file_id = getattr(photos[-1], "file_id", None) if photos else None
    if not isinstance(file_id, str):
        return
    _photo_file_ids.pop(path, None)
    _photo_file_ids[path] = file_id
    while len(_photo_file_ids) > _PHOTO_FILE_ID_LIMIT:
        del _photo_file_ids[next(iter(_photo_file_ids))]


_PERMANENT_TELEGRAM_ERRORS = (Forbidden, BadRequest)
# These mean "Telegram is not reachable/ready right now"; retry next tick.
_TRANSIENT_TELEGRAM_ERRORS = (NetworkError, TimedOut, RetryAfter)

# Connectivity state, so the logs say "unreachable" once and "back" once
# rather than every three seconds.
_api_reachable: Optional[bool] = None


def relink_migrated_chat(old_chat_id: int, new_chat_id: int) -> None:
    """Tell the API a group's chat id changed, so its games post to the new one.
    Best effort: a failure is logged and the caller carries on (the post is
    resent to the new id regardless, and the next ``ChatMigrated`` tries again)."""
    try:
        api_post(f"/channels/{old_chat_id}/migrate", {"new_chat_id": new_chat_id})
    except (ApiUnreachableError, requests.RequestException) as e:
        logger.warning("Could not relink migrated chat %s -> %s: %s", old_chat_id, new_chat_id, e)


def _note_reachability(reachable: bool) -> None:
    global _api_reachable
    if _api_reachable is reachable:
        return
    _api_reachable = reachable
    if reachable:
        logger.info("API reachable again; %d queued write(s) waiting", get_outbox().count_pending())
    else:
        logger.warning("API unreachable; player writes are being queued locally")


def api_reachable() -> Optional[bool]:
    """Last observed connectivity (None until the first poll)."""
    return _api_reachable


def touch_heartbeat() -> None:
    try:
        HEARTBEAT_PATH.touch()
    except OSError as e:  # /tmp missing in some odd sandbox: not worth dying for
        logger.debug("Could not touch heartbeat %s: %s", HEARTBEAT_PATH, e)


# ---------------------------------------------------------------------------
# Server -> player
# ---------------------------------------------------------------------------

def render_notification(item: dict[str, Any], now: Optional[datetime] = None) -> str:
    """The text to send for one outbox row, with a "delayed" prefix when late."""
    text = item.get("message", "")
    created_raw = item.get("created_at")
    if not created_raw:
        return text
    try:
        created = datetime.fromisoformat(created_raw)
    except ValueError:
        return text
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now - created < LATE_THRESHOLD:
        return text
    if created.date() == now.date():
        stamp = f"{created:%H:%M} UTC"
    else:
        stamp = f"{created:%Y-%m-%d %H:%M} UTC"
    return f"⏱ Delayed notification (from {stamp}):\n{text}"


async def _send_outbox_item(bot: Any, chat_id: int, item: dict[str, Any]) -> None:
    """Deliver one outbox row by its ``kind``. Raises on a Telegram-side failure
    exactly like a bare ``bot.send_message`` would, so the caller's existing
    permanent/transient handling covers every kind without change.

    ``"dm"`` (the default, a player DM) uses ``render_notification`` (adds the
    "delayed" prefix when late) and never a ``parse_mode`` -- unchanged.

    ``"channel_text"`` covers every plain-message channel post (turn
    notifications, forwarded broadcasts, manually-posted broadcasts, timeline/
    dashboard/battle-results updates, proposal posts): ``payload.parse_mode``
    (default ``None``, i.e. plain text), ``payload.buttons`` (an inline
    keyboard, as a list of rows of ``{"text", "callback_data"}``, e.g. a
    proposal's vote buttons), and ``payload.reply_to_message_id`` (manual
    broadcast threading) are all optional and all server-decided, since the
    server already knows whether it escaped the text for Markdown and what a
    proposal's buttons should be. An *automatically forwarded* broadcast
    carries a player's raw text and deliberately gets none of these -- an
    unescaped `_`/`*` in it would either 400 the whole send under Markdown or
    render garbled, matching why the DM path above has never used a
    ``parse_mode``.

    ``"channel_map"`` fetches the image itself from ``payload["path"]`` (a turn's
    orders map or its result, by turn number) -- or, for rows queued before paths
    existed, ``GET /games/{id}/map`` -- because the API has no filesystem in common
    with this container to hand a rendered file through.

    ``"channel_create_thread"`` creates a forum topic named by ``message``.
    Fire-and-forget like everything else here: the created thread id is not
    reported back (nothing downstream reads one yet), only that the channel
    actually received the topic, which -- before this -- it silently never did.
    """
    kind = item.get("kind", "dm")
    payload = item.get("payload") or {}
    if kind == "channel_map":
        game_id = payload.get("game_id")
        path = payload.get("path")
        caption = item.get("message") or None
        # Only a turn's own map is a stable image. The legacy "current map" path is
        # not: it changes when the game advances, so it is never remembered.
        file_id = _photo_file_ids.get(path) if path else None
        if file_id is not None:
            try:
                await bot.send_photo(chat_id=chat_id, photo=file_id, caption=caption)
                return
            except BadRequest as e:
                # A stale file_id looks the same as a bad chat here; uploading the
                # bytes settles it either way (and refreshes the entry).
                logger.info("Telegram refused cached file_id for %s (%s); uploading it again", path, e)
                _photo_file_ids.pop(path, None)
        img_bytes = await asyncio.to_thread(api_get_bytes, path or f"/games/{game_id}/map")
        sent = await bot.send_photo(chat_id=chat_id, photo=BytesIO(img_bytes), caption=caption)
        if path:
            _remember_photo(path, sent)
    elif kind == "channel_create_thread":
        await bot.create_forum_topic(chat_id=chat_id, name=item.get("message") or "Discussion")
    elif kind == "channel_text":
        await bot.send_message(
            chat_id=chat_id,
            text=render_notification(item),  # a late group post is marked, as a DM is
            parse_mode=payload.get("parse_mode"),
            reply_markup=_dm_start_button(bot, payload.get("dm_start")) or _inline_keyboard(payload.get("buttons")),
            reply_to_message_id=payload.get("reply_to_message_id"),
        )
    else:
        # A player DM may carry buttons too: "turn processed" and "deadline in
        # 10 minutes" come with Enter orders / Map / Game menu (``g|`` callbacks,
        # routed to hub.py), so the player acts on the message itself.
        await bot.send_message(
            chat_id=chat_id,
            text=render_notification(item),
            reply_markup=_inline_keyboard(payload.get("buttons")),
        )


_DM_START_LABELS = {
    "orders": "📝 Send my orders (private chat)",
    "join": "🎮 Join this game (private chat)",
    "game": "🎮 Open the game (private chat)",
}


def _dm_start_button(bot: Any, dm_start: Optional[str]) -> Optional[InlineKeyboardMarkup]:
    """A group post's one button: a link that opens a private chat with the bot
    at ``/start <dm_start>`` (see ``games.start``). Never a callback button: in a
    group, whatever is pressed, everyone sees."""
    username = getattr(bot, "username", None)
    if not dm_start or not username:
        return None
    label = _DM_START_LABELS.get(dm_start.split("_", 1)[0], "Open a private chat")
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, url=f"https://t.me/{username}?start={dm_start}")]])


def _inline_keyboard(buttons: Optional[list[list[dict[str, str]]]]) -> Optional[InlineKeyboardMarkup]:
    """``payload.buttons`` (rows of ``{"text", "callback_data"}``) as a keyboard."""
    if not buttons:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(b["text"], callback_data=b["callback_data"]) for b in row] for row in buttons]
    )


async def deliver_pending_notifications(bot: Any, limit: int = 50) -> tuple[int, int]:
    """One poll: fetch, send, ack. Returns ``(delivered, permanently_failed)``.

    A transient Telegram error stops the batch (the remaining rows are not
    acked and come back next poll) so ordering is preserved. A permanent one
    is reported in the ack as failed so the server stops offering the row.
    """
    try:
        page = await asyncio.to_thread(
            api_get, "/bot/outbox", timeout=NOTIFY_HTTP_TIMEOUT,
            params={"limit": limit, "wait": f"{NOTIFY_WAIT_SECONDS:g}"},
        )
    except ApiUnreachableError:
        _note_reachability(False)
        return 0, 0
    _note_reachability(True)
    items = page.get("items", []) if page else []
    if not items:
        return 0, 0

    delivered: list[int] = []
    failed: dict[int, str] = {}
    for item in items:
        try:
            chat_id = int(item["telegram_id"])
            try:
                await _send_outbox_item(bot, chat_id, item)
            except ChatMigrated as migrated:
                # A group upgraded to a supergroup: the old id is dead for good, and
                # Telegram names the new one. Resend there; a row that still fails is
                # handled below like any other (it never blocks the queue by itself).
                chat_id = int(migrated.new_chat_id)
                await asyncio.to_thread(relink_migrated_chat, int(item["telegram_id"]), chat_id)
                logger.warning("Chat %s migrated to %s; resending #%s", item["telegram_id"], chat_id, item["id"])
                await _send_outbox_item(bot, chat_id, item)
        except _PERMANENT_TELEGRAM_ERRORS as e:
            failed[int(item["id"])] = f"{type(e).__name__}: {e}"
            logger.warning("Notification #%s to %s permanently undeliverable: %s", item["id"], chat_id, e)
        except TelegramError as e:
            # Transient (NetworkError, TimedOut, RetryAfter) or anything else Telegram
            # says that is not about this one chat (InvalidToken, Conflict, ...): do not
            # ack, so a rotated token cannot silently discard the queue; retry next poll.
            logger.warning("Telegram not ready while delivering #%s: %s; will retry", item["id"], e)
            break
        except ApiUnreachableError:
            # A map row fetches its image from the API mid-send; lost it: retry later.
            _note_reachability(False)
            break
        except requests.HTTPError as e:
            # The API refused the image (no such turn, or a render error). Retrying
            # would fail the same way -- and an unacked row blocks every one after it.
            failed[int(item["id"])] = f"image unavailable: {e}"
            logger.warning("Notification #%s: could not fetch its image: %s", item["id"], e)
        except Exception as e:  # noqa: BLE001 -- boundary: one malformed row must not wedge the queue
            # A bug on one row (a payload the sender cannot handle) would otherwise
            # raise out of the batch: nothing delivered so far gets acked (it is resent
            # every poll) and this row is offered again forever. Report it failed.
            failed[int(item["id"])] = f"bot error: {type(e).__name__}: {e}"
            logger.exception("Notification #%s could not be sent", item["id"])
        else:
            delivered.append(int(item["id"]))

    if delivered or failed:
        try:
            await asyncio.to_thread(
                api_post, "/bot/outbox/ack", {"delivered": delivered, "failed": failed}
            )
        except ApiUnreachableError:
            # Sent but not acked: the rows come back next poll and the players
            # may see them twice. At-least-once is the correct side of this.
            logger.warning("Delivered %d notification(s) but could not ack them; they may repeat", len(delivered))
    return len(delivered), len(failed)


async def notification_loop(app: Application) -> None:
    loop = asyncio.get_running_loop()
    while True:
        touch_heartbeat()
        started = loop.time()
        handled = 0
        try:
            delivered, failed = await deliver_pending_notifications(app.bot)
            handled = delivered + failed
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- boundary: keep polling no matter what one tick does
            logger.exception("Notification poll failed")
        # A long-poll that handed rows over goes straight back to waiting. One
        # that came back with nothing early (an API without ``wait``, the API
        # down, Telegram refusing) waits out the minimum cycle instead.
        rest = 0.0 if handled else NOTIFY_POLL_SECONDS - (loop.time() - started)
        await asyncio.sleep(max(0.0, rest))


# ---------------------------------------------------------------------------
# Player -> server
# ---------------------------------------------------------------------------

def format_delivery_report(result: DeliveryResult) -> str:
    """The DM a player gets when a queued write finally finishes."""
    entry = result.entry
    when = entry.sent_at_label()
    if result.status == "delivered":
        lines = [f"📬 Delivered (queued since {when}): {entry.description}"]
        results = (result.response or {}).get("results")
        if isinstance(results, list) and results:
            from .orders import format_order_results  # local: orders imports api_client
            lines.append(format_order_results(results))
        return "\n".join(lines)
    if result.status == "failed":
        return (
            f"❌ Not delivered (queued since {when}): {entry.description}\n"
            f"The server kept failing ({result.error} on {MAX_SERVER_ERRORS} tries), "
            f"so I stopped trying. It did not refuse it: please send it again."
        )
    if ended_refusal(result.error) and entry.endpoint.rsplit("/", 1)[-1] in ("message", "broadcast"):
        return (
            f"❌ Not delivered (queued since {when}): {entry.description}\n"
            f"The game has ended, so your message was not sent."
        )
    return (
        f"❌ Not delivered (queued since {when}): {entry.description}\n"
        f"The server refused it: {result.error}"
    )


async def replay_outbox(bot: Any) -> list[DeliveryResult]:
    finished = await asyncio.to_thread(drain_outbox_once)
    for result in finished:
        try:
            await bot.send_message(chat_id=result.entry.chat_id, text=format_delivery_report(result))
        except _PERMANENT_TELEGRAM_ERRORS as e:
            logger.warning("Could not report outbox #%d to chat %s: %s", result.entry.id, result.entry.chat_id, e)
        except _TRANSIENT_TELEGRAM_ERRORS as e:
            logger.warning("Telegram not reachable while reporting outbox #%d: %s", result.entry.id, e)
    return finished


async def outbox_replay_loop(app: Application) -> None:
    tick = 0
    while True:
        touch_heartbeat()
        try:
            await replay_outbox(app.bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- boundary: one bad replay must not stop the loop
            logger.exception("Outbox replay failed")
        tick += 1
        if tick % 720 == 0:  # roughly hourly at the default 5 s
            try:
                get_outbox().purge_finished()
            except sqlite3.Error as e:
                logger.warning("Outbox purge failed: %s", e)
        await asyncio.sleep(OUTBOX_POLL_SECONDS)


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

_tasks: list[asyncio.Task] = []


def start_background_loops(app: Application) -> list[asyncio.Task]:
    """Start both loops on the running event loop (call from ``post_init``)."""
    loop = asyncio.get_running_loop()
    _tasks[:] = [
        loop.create_task(notification_loop(app), name="diplomacy-notifications"),
        loop.create_task(outbox_replay_loop(app), name="diplomacy-outbox-replay"),
    ]
    logger.info(
        "Background loops started (notifications long-polled, up to %.0fs per poll; outbox replay every %.0fs); "
        "%d queued write(s)",
        NOTIFY_WAIT_SECONDS, OUTBOX_POLL_SECONDS, get_outbox().count_pending(),
    )
    return list(_tasks)


async def stop_background_loops(app: Application) -> None:
    for task in _tasks:
        task.cancel()
    for task in _tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
    _tasks.clear()


# ---------------------------------------------------------------------------
# /queue
# ---------------------------------------------------------------------------

def _finished_mark(e: Any) -> tuple[str, str]:
    """``/queue``'s mark for a finished entry: delivered is not the same as
    accepted, since ``set_orders`` answers 200 with a per-order verdict."""
    if e.state != "delivered":
        return "❌", ""
    results = (e.response or {}).get("results")
    if isinstance(results, list) and results:
        ok = sum(1 for r in results if r.get("success"))
        if ok == 0:
            return "❌", " -- rejected"
        if ok < len(results):
            return "⚠️", f" -- {len(results) - ok} of {len(results)} orders rejected"
    return "✅", ""


async def queue_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show this player's queued writes and the last few finished ones."""
    user = update.effective_user
    if not user or not update.message:
        return
    outbox = get_outbox()
    pending = outbox.pending(chat_id=user.id)
    recent = outbox.recent(chat_id=user.id, limit=5)

    reachable = api_reachable()
    if reachable is None:
        link = "unknown (no poll yet)"
    else:
        link = "✅ reachable" if reachable else "⚠️ unreachable -- writes are being queued"
    lines = [f"🔗 Game server: {link}"]

    if pending:
        lines.append(f"\n📮 Queued ({len(pending)}), oldest first:")
        for e in pending:
            detail = f" -- {e.attempts} attempt{'s' if e.attempts != 1 else ''}" if e.attempts else ""
            lines.append(f"• #{e.id} {e.sent_at_label()}: {e.description}{detail}")
    else:
        lines.append("\n📮 Nothing queued.")

    if recent:
        lines.append("\n🕘 Recently finished:")
        for e in recent:
            mark, note = _finished_mark(e)
            lines.append(f"• {mark} #{e.id} {e.sent_at_label()}: {e.description}{note}")

    await update.message.reply_text("\n".join(lines))
