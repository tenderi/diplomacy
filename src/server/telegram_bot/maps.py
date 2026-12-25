"""
Map display commands for the Telegram bot.

The bot is a thin client over the HTTP API -- it never imports the engine or
the SVG/PNG board-drawing package. Every map image shown here is fetched as
raw PNG bytes from a ``server.api.routes.maps`` endpoint via
``api_client.api_get_bytes``; the server does all unit-shape conversion and
board drawing itself.
"""
import logging
from io import BytesIO

import requests

from telegram import Update
from telegram.ext import ContextTypes

from .api_client import api_get_bytes
from .game_context import (
    GameContextError, group_read_game, in_group, is_game_id, is_turn, private_read_game, resolve_game_and_power,
)

logger = logging.getLogger("diplomacy.telegram_bot.maps")


async def send_default_map(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the unit-less standard board, fetched from ``GET /maps/standard/preview.png``.

    The server renders and caches this PNG (see ``server.api.routes.maps``); the
    bot just relays the bytes.
    """
    try:
        img_bytes = api_get_bytes("/maps/standard/preview.png")
    except requests.RequestException as e:
        error_msg = f"❌ Error fetching standard map: {e}"
        if update.callback_query:
            await update.callback_query.edit_message_text(error_msg)
        else:
            await update.message.reply_text(error_msg)
        return

    caption = (
        "🗺️ *Standard Diplomacy Map*\n\n"
        "This is the classic Diplomacy board showing:\n"
        "🏰 *7 Great Powers:* Austria, England, France, Germany, Italy, Russia, Turkey\n"
        "🏙️ *Supply Centers:* Cities that provide military units\n"
        "🌊 *Seas & Land:* Different movement rules for fleets vs armies\n\n"
        "🎲 *Ready to play?* Use the menu to join a game!"
    )
    if update.callback_query:
        await update.callback_query.message.reply_photo(
            photo=BytesIO(img_bytes), caption=caption, parse_mode='Markdown'
        )
    else:
        await update.message.reply_photo(
            photo=BytesIO(img_bytes), caption=caption, parse_mode='Markdown'
        )


async def send_game_map(update: Update, context: ContextTypes.DEFAULT_TYPE, game_id: str) -> None:
    """Send the live game map with current state, fetched from ``GET /games/{id}/map``."""
    try:
        img_bytes = api_get_bytes(f"/games/{game_id}/map")
    except requests.RequestException as e:
        error_msg = f"❌ Error generating game map: {e}"
        if update.callback_query:
            await update.callback_query.edit_message_text(error_msg)
        else:
            await update.message.reply_text(error_msg)
        return

    caption = f"🗺️ *Game {game_id} Map*"
    if update.callback_query:
        await update.callback_query.message.reply_photo(
            photo=BytesIO(img_bytes), caption=caption, parse_mode='Markdown'
        )
    else:
        await update.message.reply_photo(
            photo=BytesIO(img_bytes), caption=caption, parse_mode='Markdown'
        )


async def map_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /map <game_id> to display a game map. In a group, a bare /map is
    the group's game, and an id for any other game is refused."""
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Map command failed: No user context.")
        return
    args = context.args if context.args is not None else []
    if in_group(update.effective_chat):
        try:
            game_id = group_read_game(update.effective_chat.id, args[0] if args else None)
        except GameContextError as e:
            await update.message.reply_text(e.message)
            return
        except requests.RequestException as e:
            await update.message.reply_text(f"Could not find this group's game: {e}")
            return
        await send_game_map(update, context, game_id)
        return
    if len(args) < 1:
        try:
            game_id, _power = resolve_game_and_power(str(user.id))
        except GameContextError as e:
            await update.message.reply_text(e.message)
            return
        except requests.RequestException as e:
            await update.message.reply_text(f"Could not find your game: {e}")
            return
        await send_game_map(update, context, game_id)
        return
    if not is_game_id(args[0]):
        await update.message.reply_text("Usage: /map <game_id> -- the game id is a number.")
        return
    try:
        # Another game than the caller's own: only an open one (EU-M3).
        game_id = private_read_game(str(user.id), args[0])
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"Could not find game {args[0]}: {e}")
        return
    await send_game_map(update, context, game_id)


async def replay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /replay command to show a historical game state.

    Fetches ``GET /games/{id}/map/history/{turn}`` -- a PNG rendered server-side
    from the persisted ``map_snapshots`` row for that turn.
    """
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Replay command failed: No user context.")
        return
    args = context.args if context.args is not None else []
    if len(args) < 2:
        await update.message.reply_text("Usage: /replay <game_id> <turn>")
        return
    game_id, turn = args[0], args[1]
    if not is_game_id(game_id) or not is_turn(turn):
        await update.message.reply_text(
            "Usage: /replay <game_id> <turn> -- a game number, and a turn number (3) or phase (S1901M)."
        )
        return
    try:
        # In a group only the group's game; in private the caller's own games
        # or an open one -- never a group or password game they are not in (EU-M3).
        if in_group(update.effective_chat):
            game_id = group_read_game(update.effective_chat.id, game_id)
        else:
            game_id = private_read_game(str(user.id), game_id)
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"Could not find game {game_id}: {e}")
        return
    try:
        headers: dict[str, str] = {}
        img_bytes = api_get_bytes(f"/games/{game_id}/map/history/{turn}", headers_out=headers)
    except requests.RequestException as e:
        await update.message.reply_text(f"No board state found for game {game_id} turn {turn}: {e}")
        return
    phase = headers.get("X-Phase-Code")
    label = f"turn {turn}" + (f" ({phase})" if phase else "")
    await update.message.reply_photo(photo=BytesIO(img_bytes), caption=f"Board for game {game_id}, {label}")
