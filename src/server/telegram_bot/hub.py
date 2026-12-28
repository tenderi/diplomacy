"""The game menu ("hub"): everything about one game, one tap away.

Before this the bot had two navigation systems that did not meet -- a reply
keyboard of global menus (My Orders / View Map / Messages ...) and forty-odd
commands, most taking a game id -- and neither was organised around a game,
which is how people play ("what's happening in game 3?"). Button menus also
dropped the game they were opened from: "Submit Interactive Orders" called
``/selectunit`` with no game id, which failed for anyone in two games.

Now:

- ``/games`` (the 🎮 My games key) lists your games; one tap opens a game's
  menu, and with a single game it opens straight away.
- The menu (``g|{game_id}|hub``) shows the game's status and buttons for every
  action on it: order all units / one unit, your orders, map, messages,
  deadline, ready/not ready and -- for the game's creator -- process now.
- Every button carries its game id (``g|{game_id}|{action}[|arg]``), and
  opening a game makes it your *current game*, so bare commands (``/orderall``,
  ``/status``, ...) act on it without an id (``game_context``).
- Server notifications ("turn processed", "deadline in 10 minutes") carry the
  same ``g|`` buttons, built by ``api.shared.game_buttons``.
- A message to another power is written as a plain chat message after tapping
  its name, not as ``/message 3 FRANCE ...``; a private game's password is
  asked for the same way (``handle_awaited_text``).
"""
from __future__ import annotations

import logging
import time
from io import BytesIO
from typing import Any, Optional

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .api_client import api_get, api_post, api_get_bytes, api_post_reliable, queued_reply
from .game_context import GameContextError, current_game, fetch_user_games, resolve_game_and_power
from .games import (
    post_draw_vote, _draw_would_end, draw_confirm_prompt, draw_confirm_keyboard,
    AWAITING, POWERS, is_group_member, format_deadline, join_game_attempt, propose_deadline, set_wait_flag, status_text,
    vote_deadline, withdraw_deadline, _format_proposal,
)
from .messages import recent_messages_text, send_diplomatic_message
from .utils import eliminated_note, ending_outcome, game_end_line, game_over_note, lobby_text, phase_label
from .orders import (
    process_warning_lines,
    orderable_units,
    Sender, next_step_keyboard, adjustment_duty, my_orders_text, orderhistory_text, retreat_duty, process_anyway_data, run_process_turn, show_unit_picker, start_order_walk,
)

logger = logging.getLogger("diplomacy.telegram_bot.hub")

# Deadline lengths offered as buttons; any other value is still /deadline's job.
DEADLINE_CHOICES = (12, 24, 48)


# The Messages screen's "recipient" for an anonymous broadcast (a rumour).
RUMOUR = "RUMOUR"


# A compose prompt left alone this long is stale: a later typed order must not go out
# as a message to a power (EP1).
COMPOSE_TTL_SECONDS = 600


def clear_compose(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Drop a pending "type your message" prompt (any other action abandons it).
    Other awaited text (a join password) is left alone."""
    awaiting = context.user_data.get(AWAITING)
    if awaiting and awaiting.get("kind") == "compose":
        context.user_data.pop(AWAITING, None)


async def clear_compose_on_other_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Registered ahead of every other handler: a command (but /cancel, which
    answers for itself) or a button that is not a game-menu button abandons a
    compose prompt. Game-menu buttons clear it in ``handle_game_callback``."""
    query = update.callback_query
    if query is not None:
        if not str(query.data or "").startswith("g|"):
            clear_compose(context)
        return
    text = (update.message.text or "") if update.message else ""
    if text.startswith("/") and text.split()[0].split("@")[0].lower() != "/cancel":
        clear_compose(context)


def _btn(text: str, game_id: str, action: str, arg: Optional[str] = None) -> InlineKeyboardButton:
    data = f"g|{game_id}|{action}" + (f"|{arg}" if arg is not None else "")
    return InlineKeyboardButton(text, callback_data=data)


def _back(game_id: str) -> list[InlineKeyboardButton]:
    return [_btn("⬅️ Game menu", game_id, "hub")]


# -- the games list -------------------------------------------------------------

def _games_list_view(user_id: str) -> tuple[str, InlineKeyboardMarkup]:
    games = fetch_user_games(user_id)
    if not games:
        return (
            "🎮 *You're not in any games yet.*\n\nFind one to join, queue for the next, or try a solo demo.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🎲 Find a game", callback_data="find_game")]]),
        )
    current = current_game(user_id)
    rows = []
    for g in games[:20]:
        game_id = str(g["game_id"])
        star = "⭐ " if game_id == current else ""
        rows.append([_btn(f"{star}Game {game_id} · {g['power']}", game_id, "hub")])
    rows.append([InlineKeyboardButton("🎲 Find another game", callback_data="find_game")])
    return f"🎮 *Your games* ({len(games)})\n\nOpen one to order, see the map or message players.", InlineKeyboardMarkup(rows)


async def games(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/games (and the 🎮 My games key): your games; with just one, its menu."""
    user = update.effective_user
    if not user or not update.message:
        return
    user_id = str(user.id)
    send = _replier(update)
    try:
        listed = fetch_user_games(user_id)
    except requests.RequestException as e:
        await update.message.reply_text(f"Could not load your games: {e}")
        return
    if len(listed) == 1:
        await show_hub(send, user_id, str(listed[0]["game_id"]))
        return
    text, markup = _games_list_view(user_id)
    await send(text, reply_markup=markup)


async def game_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/game [id] -- open a game's menu (and make it your current game)."""
    user = update.effective_user
    if not user or not update.message:
        return
    args = context.args or []
    user_id = str(user.id)
    send = _replier(update)
    try:
        game_id, _power = resolve_game_and_power(user_id, args[0] if args else None)
    except GameContextError as e:
        if args:
            await update.message.reply_text(e.message)
            return
        try:
            text, markup = _games_list_view(user_id)
        except requests.RequestException as err:
            await update.message.reply_text(f"Could not load your games: {err}")
            return
        await send(text, reply_markup=markup)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"Could not load your games: {e}")
        return
    await show_hub(send, user_id, game_id)


# -- the game menu --------------------------------------------------------------

def _order_row(game_id: str, legal: Optional[dict]) -> list[InlineKeyboardButton]:
    """The game menu's order buttons. In an adjustment phase they say what is owed
    (builds or disbands) and a power owing nothing gets none: both led to dead ends."""
    if legal and legal.get("phase_type") == "ADJUSTMENT":
        action = (legal.get("adjustment") or {}).get("action")
        if action == "build":
            return [_btn("🏗️ Builds", game_id, "all")]
        if action == "disband":
            return [_btn("✂️ Disbands", game_id, "all")]
        return []
    if legal and legal.get("phase_type") in ("MOVEMENT", "RETREAT") and not orderable_units(legal):
        return []
    return [_btn("📝 Order all units", game_id, "all"), _btn("🎯 One unit", game_id, "one")]


_ENDED = ("COMPLETED", "FINISHED", "DRAWN", "ENDED")


def _hub_keyboard(
    game_id: str, power: str, state: dict, orders_status: Optional[dict], is_creator: bool,
    legal: Optional[dict] = None, proposal_pending: bool = False, only_human: bool = False,
) -> InlineKeyboardMarkup:
    out = bool((legal or {}).get("eliminated"))
    if str(state.get("status", "")).upper() in _ENDED:
        return InlineKeyboardMarkup([
            [_btn("🗺 Final map", game_id, "map"), _btn("📜 Order history", game_id, "hist")],
            [_btn("💬 Messages", game_id, "msgs")],
            [InlineKeyboardButton("⬅️ All games", callback_data="my_games")],
        ])
    order_row = [] if lobby_text(game_id, orders_status) else _order_row(game_id, legal)
    rows = [
        *([order_row] if order_row else []),
        [_btn("📋 My orders", game_id, "view"), _btn("🗺 Map", game_id, "map")],
        [_btn("💬 Messages", game_id, "msgs"), _btn("⏰ Deadline (vote pending)" if proposal_pending else "⏰ Deadline", game_id, "dl")],
    ]
    if not out and orders_status and orders_status.get("auto_process") and not lobby_text(game_id, orders_status):
        if power in (orders_status.get("waiting") or []):
            rows.append([_btn("✅ I'm ready (let the turn run)", game_id, "rd")])
        elif not only_human:  # nobody else could process the turn: waiting would stall it
            rows.append([_btn("✋ Wait for me before processing", game_id, "nr")])
    if is_creator:
        rows.append([_btn("⚙️ Process turn now", game_id, "pt", (orders_status or {}).get("phase") or None)])
    if not out:
        rows.append([_btn("🏳️ Concede", game_id, "cd")])
    rows.append([_btn("🔄 Refresh", game_id, "hub"), InlineKeyboardButton("⬅️ All games", callback_data="my_games")])
    return InlineKeyboardMarkup(rows)


async def show_hub(send: Sender, user_id: str, game_id: str) -> None:
    """Show ``game_id``'s menu: its status, and a button for every action on it."""
    try:
        game_id, power = resolve_game_and_power(user_id, game_id)
        games_list = fetch_user_games(user_id)
        text = status_text(game_id, power, user_id, title=f"🎮 *Game {game_id} · {power}*")
        state = api_get(f"/games/{game_id}/state") or {}
    except GameContextError as e:
        await send(e.message)
        return
    except requests.RequestException as e:
        await send(f"Could not load game {game_id}: {e}", parse_mode=None)
        return
    try:
        orders_status = api_get(f"/games/{game_id}/orders_status", telegram_id=user_id)
    except requests.RequestException:
        orders_status = None
    is_creator = any(str(g["game_id"]) == game_id and g.get("is_creator") for g in games_list)
    legal: Optional[dict] = None
    over = str(state.get("status", "")).upper() in _ENDED
    if not over and str(state.get("phase_type", "")).upper() in ("ADJUSTMENT", "MOVEMENT", "RETREAT"):
        try:
            legal = api_get(f"/games/{game_id}/legal_orders/{power}")
        except requests.RequestException:
            legal = None
        if legal and legal.get("eliminated"):
            text += "\n" + eliminated_note(power)
        elif legal and legal.get("phase_type") == "ADJUSTMENT":
            try:
                mine = api_get(f"/games/{game_id}/orders/{power}", telegram_id=user_id) or {}
            except requests.RequestException:
                mine = {}
            text += f"\n{adjustment_duty(legal, mine.get('orders') or [])}"
        elif legal and legal.get("phase_type") == "RETREAT" and retreat_duty(legal):
            text += "\n" + retreat_duty(legal)
        elif legal and legal.get("phase_type") in ("MOVEMENT", "RETREAT") and not orderable_units(legal):
            text += "\n" + "You have nothing to order this phase; wait for the other powers."
    try:
        pending = bool((api_get(f"/games/{game_id}/deadline") or {}).get("pending_proposal"))
    except requests.RequestException:
        pending = False
    only_human = False
    if orders_status and orders_status.get("auto_process") and power not in (orders_status.get("waiting") or []):
        only_human = _only_human(game_id)
    await send(text, reply_markup=_hub_keyboard(game_id, power, state, orders_status, is_creator, legal, pending, only_human))


def _only_human(game_id: str) -> bool:
    """True when exactly one seat of the game is held by a player (a demo's other
    powers are the computer's). False when the API can't say."""
    try:
        seats = api_get(f"/games/{game_id}/players") or []
    except requests.RequestException:
        return False
    held = [
        p for p in seats
        if not p.get("out") and p.get("seated", p.get("user_id") is not None or bool(p.get("nickname")))
    ]
    return len(held) == 1


# -- the g| callback router -------------------------------------------------------

async def handle_game_callback(query: Any, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """``g|{game_id}|{action}[|arg]`` -- every game-menu button, and the buttons on
    server notifications. Resolving the game also makes it the current game."""
    parts = data.split("|")
    game_id, action = parts[1], parts[2]
    arg = parts[3] if len(parts) > 3 else None
    user_id = str(query.from_user.id)

    async def edit(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None, parse_mode: Optional[str] = 'Markdown') -> None:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode=parse_mode)

    async def reply(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None, parse_mode: Optional[str] = 'Markdown') -> None:
        await query.message.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)

    # A button under a server notification (``|n``, see api.shared.game_buttons)
    # answers in a new message, so the notification ("turn processed in game 3")
    # stays readable; menu buttons edit their menu in place. A photo (the map from
    # ``_send_map``) has no text to edit, so its buttons answer in a new message too.
    send = edit if query.message.text is not None else reply
    if arg == "n" or (len(parts) > 4 and parts[4] == "n"):  # ``|n`` after an argument too: ``msg|FRANCE|n``
        send = reply
        if arg == "n":
            arg = None

    try:
        game_id, power = resolve_game_and_power(user_id, game_id)
    except GameContextError as e:
        await send(e.message, reply_markup=next_step_keyboard(), parse_mode=None)
        return
    except requests.RequestException as e:
        await send(f"Could not load game {game_id}: {e}", reply_markup=next_step_keyboard(game_id), parse_mode=None)
        return

    if action != "msg":
        clear_compose(context)  # any other tap abandons a half-written message (EP1)

    if action == "hub":
        await show_hub(send, user_id, game_id)
    elif action == "all":
        await start_order_walk(send, context, user_id, game_id)
    elif action == "one":
        await show_unit_picker(send, context, user_id, game_id)
    elif action == "view":
        await send(
            my_orders_text(game_id, power, user_id),
            reply_markup=InlineKeyboardMarkup([
                [_btn("🗑 Clear my orders", game_id, "clr"), _btn("📜 History", game_id, "hist")],
                _back(game_id),
            ]),
            parse_mode=None,
        )
    elif action == "clr":
        # The confirmation clears the phase asked about here, not whichever is
        # current when "Yes" is tapped (EF1). The phase rides in the button's
        # callback data, so a second tap on an old confirmation, or one after a
        # bot restart, is still pinned to it.
        try:
            phase = (api_get(f"/games/{game_id}/state") or {}).get("phase")
        except requests.RequestException:
            phase = None
        when = f"for {phase_label(phase)}" if phase else "for this turn"
        await send(
            f"Clear all your orders in game {game_id} {when}?",
            reply_markup=InlineKeyboardMarkup([[_btn("🗑 Yes, clear them", game_id, "clrok", phase)], _back(game_id)]),
            parse_mode=None,
        )
    elif action == "clrok":
        await send(_clear_orders(query.from_user.id, user_id, game_id, power, arg), reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=None)
    elif action == "hist":
        await send(orderhistory_text(game_id), reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=None)
    elif action == "map":
        await _send_map(query, game_id, power)
    elif action == "msgs":
        await _show_messages(send, user_id, game_id, power)
    elif action == "msg":
        if arg in POWERS and _power_is_out(game_id, arg):
            # A Reply button on an old DM can outlive its sender: don't ask for
            # text the API would refuse with a 409 (a conceded or eliminated power).
            await send(
                f"{arg.title()} is out of game {game_id} and can no longer receive messages.",
                reply_markup=InlineKeyboardMarkup([[_btn("✉️ Messages", game_id, "msgs"), _btn("🎮 Game menu", game_id, "hub")]]),
                parse_mode=None,
            )
            return
        context.user_data[AWAITING] = {"kind": "compose", "game_id": game_id, "recipient": arg, "at": time.time()}
        who = {"ALL": "everyone", RUMOUR: "everyone, as an anonymous rumour"}.get(arg or "", arg)
        await send(
            f"✏️ Type your message to {who} (game {game_id}) and send it. /cancel to stop.",
            reply_markup=InlineKeyboardMarkup([[_btn("❌ Cancel", game_id, "msgs"), _btn("🎮 Game menu", game_id, "hub")]]),
            parse_mode=None,
        )
    elif action == "dl":
        await _show_deadline(send, game_id, power)
    elif action == "dlp":
        hours = None if arg == "clear" else float(arg or 24)
        text, mode = propose_deadline(game_id, power, user_id, hours)
        await send(text, reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=mode)
    elif action == "dlv":
        text, mode = vote_deadline(game_id, power, user_id, arg == "yes")
        await send(text, reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=mode)
    elif action == "dlw":
        await send(withdraw_deadline(game_id, power, user_id), reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=None)
    elif action in ("nr", "rd"):
        await send(
            set_wait_flag(game_id, power, user_id, action == "nr"),
            reply_markup=InlineKeyboardMarkup([_back(game_id)]),
            parse_mode=None,
        )
    elif action == "pt":
        await _process_turn(send, user_id, game_id, arg, power)
    elif action == "cd":
        over = concede_refusal(game_id)
        if over:
            await send(over, reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=None)
        else:
            await send(concede_prompt(game_id, power), reply_markup=concede_keyboard(game_id), parse_mode=None)
    elif action == "dr":
        # "Agree to draw" under a draw-vote DM: it votes in the phase the DM was about
        # (pinned in the callback, as ``clrok`` does), never in a later one, and the
        # vote that would end the game asks first.
        refusal = _stale_draw_button(game_id, arg)
        if refusal:
            await send(refusal, reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=None)
        elif _draw_would_end(game_id, power):
            await send(draw_confirm_prompt(game_id), reply_markup=draw_confirm_keyboard(game_id), parse_mode=None)
        else:
            text, mode = post_draw_vote(game_id, power, user_id, True)
            await send(text, reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=mode)
    elif action == "drok":
        text, mode = post_draw_vote(game_id, power, user_id, True)
        await send(text, reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=mode)
    elif action == "cdok":
        await send(concede_game(game_id, power, user_id), reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=None)


def _stale_draw_button(game_id: str, phase: Optional[str]) -> Optional[str]:
    """Why an "Agree to draw" button can no longer vote: the game is over, or the
    phase it was sent for is past. None when it can, or the API can't say."""
    try:
        status = api_get(f"/games/{game_id}/draw_vote_status") or {}
    except requests.RequestException:
        return None
    if str(status.get("game_status", "")).upper() in _ENDED:
        return f"Game {game_id} is over: there is nothing left to vote on."
    if phase and status.get("phase") and status["phase"] != phase:
        return (
            f"That draw vote was for {phase_label(phase)}, which is over. "
            "Nothing was voted; use /draw to vote in the current phase."
        )
    return None


def concede_prompt(game_id: str, power: str) -> str:
    return (
        f"Concede game {game_id} as {power}? Your units are removed from the board and you "
        f"are out of the game as {power}; the others play on. This cannot be undone."
    )


def concede_refusal(game_id: str) -> Optional[str]:
    """Why ``game_id`` can't be conceded, before the player is asked: it is over.
    None when it can, or when the API can't say (the API refuses it then)."""
    try:
        state = api_get(f"/games/{game_id}/state") or {}
    except requests.RequestException:
        return None
    if str(state.get("status", "")).upper() in _ENDED:
        return f"Game {game_id} is over: there is nothing left to concede."
    return None


def concede_keyboard(game_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("🏳️ Yes, concede", game_id, "cdok"), _btn("No, keep playing", game_id, "hub")]])


def concede_game(game_id: str, power: str, user_id: str) -> str:
    """Concede ``power`` via ``POST /games/{id}/concede``; returns the reply.

    A plain ``api_post``, not ``api_post_reliable``: the player is looking at the
    answer, and replaying a concession later -- after they changed their mind, or
    after a seat was refilled -- would be wrong. If the API is unreachable they
    are told so and can tap again. A refusal (409: already conceded, game over,
    the turn moved on) is shown as the API worded it.
    """
    try:
        result = api_post(f"/games/{game_id}/concede", {"power": power, "telegram_id": user_id})
    except requests.RequestException as e:
        return f"Could not concede game {game_id}: {e}"
    if result.get("game_status") == "COMPLETED":
        # Your concession ended the game (BL2/BL6/BZ1/BZ4); the announcement leaves you out.
        outcome = ending_outcome(result.get("how"), result.get("winners") or [])
        return f"🏳️ You have conceded game {game_id}, and it has ended: {outcome}."
    text = f"🏳️ You have conceded game {game_id}. {power}'s units are removed; the others play on."
    if result.get("auto_processed"):
        text += " Your seat was the last hold-up, so the turn has been processed."
    return text


async def concede(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/concede [game_id] -- give up your power for good, after a yes/no question."""
    user = update.effective_user
    if not user or not update.message:
        return
    args = context.args or []
    try:
        game_id, power = resolve_game_and_power(str(user.id), args[0] if args else None)
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"Error resolving game: {e}")
        return
    over = concede_refusal(game_id)
    if over:
        await update.message.reply_text(over)
        return
    await update.message.reply_text(concede_prompt(game_id, power), reply_markup=concede_keyboard(game_id))


def _clear_orders(chat_id: int, user_id: str, game_id: str, power: str, phase: Optional[str] = None) -> str:
    payload: dict[str, Any] = {"telegram_id": user_id}
    if phase:
        payload["expected_phase_code"] = phase
    outcome = api_post_reliable(
        f"/games/{game_id}/orders/{power}/clear",
        payload,
        chat_id=chat_id,
        description=f"clearing orders for game {game_id} ({power})",
    )
    if outcome.status == "queued":
        return queued_reply(outcome)
    if outcome.status == "rejected":
        return f"Error clearing orders: {outcome.error}"
    return f"🗑 Your orders in game {game_id} for this turn have been cleared."


async def _send_map(query: Any, game_id: str, power: str) -> None:
    """The board as a new photo message, captioned with the phase, with buttons to
    act on it: ``📝 Enter orders`` only when ``power`` has something to order."""
    try:
        img = api_get_bytes(f"/games/{game_id}/map")
    except requests.RequestException as e:
        await query.message.reply_text(f"❌ Could not draw the map for game {game_id}: {e}")
        return
    try:
        legal: Optional[dict] = api_get(f"/games/{game_id}/legal_orders/{power}")
    except requests.RequestException:
        legal = None  # no phase to name; keep the order button, as the API may be back by the tap
    caption = f"🗺 Game {game_id}"
    if legal and legal.get("phase"):
        caption += f" — {phase_label(legal['phase'])}"
    row = [_btn("🎮 Game menu", game_id, "hub")]
    if not legal or _order_row(game_id, legal):
        row.insert(0, _btn("📝 Enter orders", game_id, "all"))
    await query.message.reply_photo(photo=BytesIO(img), caption=caption, reply_markup=InlineKeyboardMarkup([row]))


def _power_is_out(game_id: str, power: str) -> bool:
    """True when ``power`` has conceded or been eliminated; False if the API can't say."""
    try:
        players = api_get(f"/games/{game_id}/players") or []
    except requests.RequestException:
        return False  # the API still refuses the message itself
    return any(p.get("power") == power and p.get("out") for p in players)


async def _show_messages(send: Sender, user_id: str, game_id: str, power: str) -> None:
    """Recent messages, and a button per power to write to (or to everyone)."""
    text = recent_messages_text(game_id, user_id, limit=10)
    try:
        players = api_get(f"/games/{game_id}/players") or []
    except requests.RequestException:
        players = []
    try:
        ended = bool(game_end_line(api_get(f"/games/{game_id}/state") or {}))
    except requests.RequestException:
        ended = False  # the API refuses a message to a finished game anyway
    if ended:
        await send(
            f"{text}\n\n{game_over_note(game_id)} Messages can no longer be sent.",
            reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=None,
        )
        return
    # ``seated``, not ``user_id``: an anonymous game never says who holds a seat.
    # ``out``: a conceded or eliminated power takes no message (the API's 409).
    seated = sorted({
        p["power"] for p in players
        if p.get("seated", p.get("user_id") is not None) and p.get("power") != power and not p.get("out")
    })
    buttons = [_btn(f"✉️ {p.title()}", game_id, "msg", p) for p in seated if p in POWERS]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append([_btn("📣 Everyone", game_id, "msg", "ALL"), _btn("🕵️ Rumour (anonymous)", game_id, "msg", RUMOUR)])
    rows.append(_back(game_id))
    await send(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=None)


async def _show_deadline(send: Sender, game_id: str, power: str) -> None:
    """The deadline, and buttons to put a change to a vote (or vote on one)."""
    try:
        if game_end_line(api_get(f"/games/{game_id}/state") or {}):
            await send(game_over_note(game_id), reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=None)
            return
    except requests.RequestException:
        pass  # the deadline read below reports an unreachable API
    try:
        data = api_get(f"/games/{game_id}/deadline") or {}
    except requests.RequestException as e:
        await send(f"Could not read the deadline for game {game_id}: {e}", reply_markup=InlineKeyboardMarkup([_back(game_id)]), parse_mode=None)
        return
    current = data.get("deadline")
    lines = [f"⏰ *Deadline for game {game_id}:* " + (format_deadline(current) if current else "none")]
    proposal = data.get("pending_proposal")
    rows: list[list[InlineKeyboardButton]] = []
    if proposal:
        lines.append("")
        lines.append(_format_proposal(game_id, proposal, power))
        voted = set(proposal.get("yes_votes") or []) | set(proposal.get("no_votes") or [])
        if power not in voted:
            rows.append([_btn("✅ Vote yes", game_id, "dlv", "yes"), _btn("❌ Vote no", game_id, "dlv", "no")])
        if proposal.get("proposed_by") == power:
            rows.append([_btn("↩️ Withdraw my proposal", game_id, "dlw")])
    else:
        lines.append("\nPropose a new deadline; it applies when a majority of players agree (`/deadline <id> <hours>` sets one at once):")
        rows.append([_btn(f"{h}h", game_id, "dlp", str(h)) for h in DEADLINE_CHOICES])
        if current:
            rows.append([_btn("No deadline", game_id, "dlp", "clear")])
    rows.append(_back(game_id))
    await send("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


async def _process_turn(
    send: Sender, user_id: str, game_id: str, pinned_phase: Optional[str] = None, power: Optional[str] = None
) -> None:
    """The creator's "Process turn now": confirm first if orders are missing."""
    try:
        status = api_get(f"/games/{game_id}/orders_status", telegram_id=user_id) or {}
    except requests.RequestException:
        status = {}
    missing = status.get("missing") or []
    waiting = status.get("waiting") or []
    # A menu shown for an earlier phase: send that phase, so the player reads
    # the server's "already processed" refusal, not a confirm for a phase they never saw.
    moved = bool(pinned_phase and status.get("phase") and status.get("phase") != pinned_phase)
    # With an empty seat the API refuses the turn whatever is missing (BA6):
    # go straight to it, so the player reads that refusal, not a confirm.
    if (missing or waiting) and not status.get("unseated") and not moved:
        warning = process_warning_lines(status, power)
        warning[-1:] = [warning[-1] + (" Process anyway?" if status.get("waiting") else "")]
        await send(
            "\n".join(warning),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Process anyway", callback_data=process_anyway_data(game_id, status))],
                _back(game_id),
            ]),
            parse_mode=None,
        )
        return
    async def plain(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None, parse_mode: Optional[str] = None) -> None:
        await send(text, reply_markup=reply_markup, parse_mode=parse_mode)

    # The phase the menu showed (an older button has none: use what was just read).
    await run_process_turn(plain, game_id, user_id, pinned_phase or status.get("phase") or None)


# -- Find a game --------------------------------------------------------------------

async def find_game(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/findgame (and the 🎲 Find a game key): open games, the queue, the demo."""
    send = _replier(update)
    user = update.effective_user
    try:
        listing = api_get("/games") or {}
        mine = {str(g["game_id"]) for g in fetch_user_games(str(user.id))} if user else set()
    except requests.RequestException as e:
        await send(f"❌ Could not load games: {e}", parse_mode=None)
        return
    games_list = listing.get("games", []) if isinstance(listing, dict) else listing
    rows = []
    for g in games_list:
        game_id = str(g.get("id"))
        if game_id in mine or g.get("map_name") == "demo" or str(g.get("status", "active")).lower() != "active":
            continue
        players, seats = g.get("player_count", 0), g.get("max_players", 7)
        if players >= seats:
            continue
        # A group's games are for its members only (games.may_join).
        if g.get("channel_id") and (user is None or not await is_group_member(context.bot, g["channel_id"], user.id)):
            continue
        lock = "🔒 " if g.get("private") else ""
        group = "👥 " if g.get("channel_id") else ""
        dealt = "🎲 " if g.get("random_powers") else ""
        rows.append([InlineKeyboardButton(f"{lock}{group}{dealt}Game {game_id} · {players}/{seats} players", callback_data=f"select_game_{game_id}")])
        if len(rows) == 8:
            break
    rows.append([InlineKeyboardButton("⏳ Queue for the next new game", callback_data="join_waiting_list")])
    rows.append([InlineKeyboardButton("🎮 Solo demo (you play Germany)", callback_data="start_demo_game")])
    intro = "Join an open game:" if len(rows) > 2 else "No open games right now."
    await send(
        f"🎲 *Find a game*\n\n{intro}\n\n"
        "👥 = a game of one of your Telegram groups.\n"
        "⏳ The queue starts a new game when 7 players are in it.\n"
        "🎮 The demo is a solo game against simple computer opponents.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


# -- typed replies --------------------------------------------------------------------

async def handle_awaited_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """If the bot asked this player for text (a message to write, a password),
    take this message as the answer. Returns whether it did."""
    awaiting = context.user_data.get(AWAITING)
    if not awaiting or not update.message or not update.effective_user:
        return False
    user = update.effective_user
    text = update.message.text or ""
    game_id = awaiting["game_id"]
    if awaiting["kind"] == "compose" and time.time() - float(awaiting.get("at", 0)) > COMPOSE_TTL_SECONDS:
        context.user_data.pop(AWAITING, None)  # abandoned: this text is not for it (EP1)
        return False
    if awaiting["kind"] == "join_password":
        try:
            await update.message.delete()  # keep the password out of the chat history
        except TelegramError:
            pass
        reply, wrong_password = join_game_attempt(user, game_id, awaiting["power"], text)
        if wrong_password:  # keep waiting: the next message is another try
            reply += "\n\nSend the password again, or /cancel."
        else:
            context.user_data.pop(AWAITING, None)
        await update.effective_chat.send_message(reply)
        return True
    context.user_data.pop(AWAITING, None)
    recipient = awaiting.get("recipient")
    reply = send_diplomatic_message(
        str(user.id), user.id, game_id, None if recipient in ("ALL", RUMOUR) else recipient, text,
        anonymous=recipient == RUMOUR,
    )
    await update.message.reply_text(
        reply,
        reply_markup=InlineKeyboardMarkup([[_btn("💬 Messages", game_id, "msgs"), _btn("🎮 Game menu", game_id, "hub")]]),
    )
    return True


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/cancel -- stop whatever the bot was waiting for you to type."""
    if not update.message:
        return
    if context.user_data.pop(AWAITING, None):
        await update.message.reply_text("OK, cancelled.")
    else:
        await update.message.reply_text("Nothing to cancel.")


def _replier(update: Update) -> Sender:
    """A ``send(text, reply_markup=None, parse_mode='Markdown')`` for this update:
    a reply to a command, or an edit of the message whose button was pressed."""
    async def send(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None, parse_mode: Optional[str] = 'Markdown') -> None:
        if update.callback_query:
            await update.callback_query.edit_message_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        elif update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    return send


async def games_list_callback(query: Any) -> None:
    """The "⬅️ All games" button."""
    try:
        text, markup = _games_list_view(str(query.from_user.id))
    except requests.RequestException as e:
        await query.edit_message_text(f"Could not load your games: {e}")
        return
    await query.edit_message_text(text, reply_markup=markup, parse_mode='Markdown')
