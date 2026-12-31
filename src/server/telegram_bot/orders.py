"""
Order management commands for the Telegram bot.

The bot is a thin client over the HTTP API -- it never imports the engine or
the renderer. Interactive order selection (``/selectunit`` and the callback
chain it kicks off) is driven entirely by ``GET
/games/{id}/legal_orders/{power}`` (see ``src/server/legal_orders.py``),
which is phase-aware (MOVEMENT / RETREAT / ADJUSTMENT) and emits canonical,
ready-to-submit order strings -- so nothing here re-derives adjacency,
coasts, or order grammar locally.
"""
import logging
import re
from collections.abc import Collection
from typing import Any, Awaitable, Callable, Optional

import requests

from telegram.error import TelegramError
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from .api_client import ApiError, api_get, api_post, api_post_reliable, queued_reply
from .game_context import GameContextError, fetch_user_games, group_read_game, in_group, resolve_game_and_power
from .utils import eliminated_note, escape_markdown, game_end_line, game_over_note, lobby_text, phase_label, phase_text

logger = logging.getLogger("diplomacy.telegram_bot.orders")

Sender = Callable[..., Awaitable[None]]


# ---------------------------------------------------------------------------
# order-string helpers (shared by the interactive selection flow)
# ---------------------------------------------------------------------------

_VERB_EMOJI = {"H": "🛑", "-": "➡️", "S": "🤝", "C": "🚢", "R": "↩️", "D": "✂️"}

# Province code -> full name, fetched once from `GET /maps/standard/provinces` and
# cached for the process. Empty until the first successful fetch; every consumer
# falls back to the bare code, which is what the bot showed before G2.
#
# **Only single-province button labels get a name** (a retreat, a build, a disband, a
# unit's plain move). Full order strings stay in
# codes: Telegram truncates a button label past 60 characters (`_order_label`
# already clamps at that), and "Army Marseilles supports Army Paris → Burgundy"
# does not fit while `A MAR S A PAR - BUR` does. Names go where a code alone is
# genuinely opaque -- picking a unit, picking whom to support, picking a convoy
# origin -- which is also where they are cheapest.
_PROVINCE_NAMES: dict[str, str] = {}
_PROVINCE_NAMES_FETCHED = False


def province_names() -> dict[str, str]:
    """The cached code -> name table, fetching it on first use.

    Best-effort: a failure caches the empty table for this process rather than
    retrying on every keystroke, because a missing display name is cosmetic and a
    per-button HTTP call would not be.

    The caught set is deliberately specific rather than a blanket
    ``except Exception`` (see ``CLAUDE.md``): a transport failure or a malformed
    payload should degrade to bare codes, but a genuine programming bug here must
    still raise instead of silently producing a code-only UI that looks like a
    server problem. ``OSError`` is the transport case and covers HTTP errors too --
    ``requests.RequestException`` (hence ``ApiError``) subclasses it.
    """
    global _PROVINCE_NAMES_FETCHED
    if not _PROVINCE_NAMES_FETCHED:
        _PROVINCE_NAMES_FETCHED = True
        try:
            body = api_get("/maps/standard/provinces")
            _PROVINCE_NAMES.update(
                {code: info["name"] for code, info in (body.get("provinces") or {}).items()
                 if info.get("name")}
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logger.warning("Province display names unavailable; falling back to codes")
    return _PROVINCE_NAMES


def _reset_province_names_cache() -> None:
    """Test hook: forget the cached table so a test can control what's fetched."""
    global _PROVINCE_NAMES_FETCHED
    _PROVINCE_NAMES_FETCHED = False
    _PROVINCE_NAMES.clear()


def _location_label(location: str) -> str:
    """``"BER"`` -> ``"Berlin (BER)"``; the code stays because orders need it.

    A coast qualifier is kept on the code half: ``"STP/SC"`` ->
    ``"St Petersburg (STP/SC)"``.
    """
    name = province_names().get(location.split("/")[0])
    return f"{name} ({location})" if name else location


def next_step_keyboard(game_id: Optional[str] = None) -> InlineKeyboardMarkup:
    """The way on from a reply that would otherwise be a dead end (an expired menu, a
    cancelled walk): the game menu and order entry when the game is known, else the
    list of the player's games."""
    if not game_id:
        return InlineKeyboardMarkup([[InlineKeyboardButton("🎮 My games", callback_data="my_games")]])
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🎮 Game menu", callback_data=f"g|{game_id}|hub"),
        InlineKeyboardButton("📝 Enter orders", callback_data=f"g|{game_id}|all"),
    ]])


def _order_verb(order_str: str) -> str:
    """The verb token of a unit-first order string (index 2), or ``""``.

    Unit-first orders (hold/move/support/convoy/retreat/disband) all have
    the shape ``"{kind} {location} {verb} ..."`` -- see the "PR2 facts" in
    ``docs/specs/fix_plan.md``: build/waive orders are verb-first
    (``"BUILD F BRE"``, ``"WAIVE"``) and never appear in a per-unit
    ``orders_by_unit`` bucket, only in the flat ``orders`` list, so this
    helper is never applied to them.
    """
    parts = order_str.split()
    if parts and parts[0] == "D":  # disbands are verb-first: "D F STP/SC"
        return "D"
    return parts[2] if len(parts) > 2 else ""


_COAST_NAMES = {"NC": "north coast", "SC": "south coast", "EC": "east coast"}
_KIND_NAMES = {"A": "army", "F": "fleet"}


def _site_label(kind: str, location: str) -> str:
    """``("F", "STP/NC")`` -> ``"fleet St Petersburg north coast (STP/NC)"``."""
    province, _, coast = location.partition("/")
    kind_name = _KIND_NAMES.get(kind, kind)
    name = province_names().get(province)
    if not name:
        return f"{kind_name} {location}"
    return f"{kind_name} {name}{' ' + _COAST_NAMES[coast] if coast in _COAST_NAMES else ''} ({location})"


def _order_label(order_str: str) -> str:
    """A short, emoji-prefixed button label for a canonical order string."""
    parts = order_str.split()
    if order_str == "WAIVE":
        label = "⏭️ Waive build"
    elif len(parts) == 3 and parts[0] == "BUILD":
        label = f"🏗️ Build {_site_label(parts[1], parts[2])}"
    elif len(parts) == 3 and parts[0] == "D":
        label = f"{_VERB_EMOJI['D']} Disband {_site_label(parts[1], parts[2])}"
    elif len(parts) == 4 and parts[2] == "R":
        label = f"{_VERB_EMOJI['R']} Retreat to {_location_label(parts[3])}"
    elif order_str.startswith("BUILD "):
        label = f"🏗️ {order_str}"
    elif len(parts) >= 4 and parts[2] == "-" and parts[3].split("/")[0] in province_names():
        # A unit's own menu already names the unit, so a move reads like a retreat:
        # "Move to Serbia (SER)". Without names (map fetch failed) it stays "A BUD - SER".
        by_convoy = " (by convoy)" if parts[4:] in (["VIA"], ["VIA", "CONVOY"]) else ""
        label = f"{_VERB_EMOJI['-']} Move to {_location_label(parts[3])}{by_convoy}"
    else:
        emoji = _VERB_EMOJI.get(_order_verb(order_str), "")
        shown = order_str
        for tail in (" VIA CONVOY", " VIA"):  # the same move as the plain one, but asking for a convoy
            if order_str.endswith(tail) and _order_verb(order_str) == "-":
                shown = f"{order_str[: -len(tail)]} (by convoy)"
                break
        label = f"{emoji} {shown}".strip()
    return label if len(label) <= 60 else label[:57] + "..."


async def _present_order_choices(
    send: Sender,
    context: ContextTypes.DEFAULT_TYPE,
    game_id: str,
    header: str,
    order_strings: list[str],
    phase: Optional[str] = None,
) -> None:
    """Cache ``order_strings`` for this game and show one button per order.

    Each button's ``callback_data`` is ``ord|{game_id}|{menu}|{idx}`` (see
    ``order_buttons``) -- never the order text itself, which overflows
    Telegram's 64-byte ``callback_data`` cap on coasted/support/convoy orders. ``send`` is any
    ``async (text, reply_markup=None) -> None`` callable, so this works from
    both a plain message reply and a callback-query edit.
    """
    if not order_strings:
        await send(f"{header}\n\n(no options available)")
        return
    keyboard = order_buttons(context, game_id, order_strings, phase=phase)
    keyboard.append([_submenu_exit(context, game_id)])
    await send(header, reply_markup=InlineKeyboardMarkup(keyboard))


def order_buttons(
    context: ContextTypes.DEFAULT_TYPE,
    game_id: str,
    order_strings: list[str],
    label: Callable[[str], str] = _order_label,
    *,
    phase: Optional[str] = None,
) -> list[list[InlineKeyboardButton]]:
    """Cache ``order_strings`` as this game's current order menu and return one
    button row per order, ``ord|{game_id}|{menu}|{idx}``.

    ``phase`` is the phase the menu was built for (``legal_orders``' ``phase``):
    an order picked from it is submitted pinned to that phase (EF1,
    ``menu_phase``), so a menu tapped after the turn moved on is refused.

    Only the newest menu per game is cached, and ``menu`` names it: a button
    from an older message (another unit's menu, an earlier walk step, a past
    phase) carries an older ``menu`` and resolves to nothing, rather than to
    whatever order now sits at its index in the newest list.
    """
    menu = int(context.user_data.get("order_menu_seq", 0)) + 1
    context.user_data["order_menu_seq"] = menu
    context.user_data.setdefault("order_menu", {})[str(game_id)] = menu
    context.user_data.setdefault("pending_orders", {})[str(game_id)] = list(order_strings)
    context.user_data.setdefault("order_menu_phase", {})[str(game_id)] = phase
    return [
        [InlineKeyboardButton(label(s), callback_data=f"ord|{game_id}|{menu}|{i}")]
        for i, s in enumerate(order_strings)
    ]


def menu_phase(context: ContextTypes.DEFAULT_TYPE, game_id: str) -> Optional[str]:
    """The phase this game's newest order menu was built for, if known."""
    phase = context.user_data.get("order_menu_phase", {}).get(str(game_id))
    return str(phase) if phase else None


def resolve_pending_order(
    context: ContextTypes.DEFAULT_TYPE, game_id: str, menu: int, idx: int
) -> Optional[str]:
    """Resolve an ``ord|{game_id}|{menu}|{idx}`` callback back to its order text.

    Returns ``None`` if the cache is missing (bot restarted, ``user_data``
    cleared), ``menu`` is not the game's newest menu, or ``idx`` is out of
    range -- callers must treat that as "selection expired", not crash.
    """
    if context.user_data.get("order_menu", {}).get(str(game_id)) != menu:
        return None
    cached = context.user_data.get("pending_orders", {}).get(str(game_id))
    if cached is None or not (0 <= idx < len(cached)):
        return None
    return cached[idx]


def order_is_for_unit(order: str, unit_key: str) -> bool:
    """Whether ``order`` is an order *for* the unit ``unit_key`` (``"F SPA/SC"``).

    Unit-first (``A MUN D``, ``F SPA/SC R MAO``) and verb-first disbands
    (``D A MUN``, ``DISBAND A MUN``) both count; the coast is ignored, so a
    stored ``F SPA R POR`` still belongs to ``F SPA/SC``. Only the ordered
    unit counts, never one named later (``A PAR S A MAR``).
    """
    words = order.upper().split()
    if words and words[0] in ("D", "DISBAND"):
        words = words[1:]
    want = unit_key.upper().split()
    if len(words) < 2 or len(want) < 2:
        return False
    return words[0] == want[0] and words[1].split("/")[0] == want[1].split("/")[0]


def orderable_units(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The units of a ``legal_orders`` payload that need a decision: in a retreat
    phase a dislodged unit with no retreat can only disband (the engine does it),
    so it is left out. Movement units are all kept."""
    units = list(data.get("units", []))
    if data.get("phase_type") != "RETREAT":
        return units
    by_unit = data.get("orders_by_unit", {})
    return [
        u for u in units
        if any(_order_verb(o) != "D" for o in by_unit.get(f"{u['kind']} {u['location']}", []))
    ]


def forced_disband_note(data: dict[str, Any]) -> str:
    """``A WAR has nowhere to retreat and is disbanded automatically.`` for each
    unit :func:`orderable_units` left out of a retreat phase, else ``""``."""
    keep = {f"{u['kind']} {u['location']}" for u in orderable_units(data)}
    gone = [k for k in (f"{u['kind']} {u['location']}" for u in data.get("units", [])) if k not in keep]
    if data.get("phase_type") != "RETREAT" or not gone:
        return ""
    return f"{', '.join(gone)} {'has' if len(gone) == 1 else 'have'} nowhere to retreat and {'is' if len(gone) == 1 else 'are'} disbanded automatically."


def retreat_context(data: dict[str, Any], unit_key: str) -> str:
    """``Your A MAR was dislodged by the attack from PAR: retreat to BUR or GAS, or
    disband. With no order it is disbanded.`` for one dislodged unit of a
    ``legal_orders`` payload (``""`` when it has no retreat: :func:`forced_disband_note`
    covers that). An attack that came by convoy has no origin and is called that."""
    targets = [
        _location_label(o.split()[-1])
        for o in data.get("orders_by_unit", {}).get(unit_key, [])
        if _order_verb(o) == "R"
    ]
    if not targets:
        return ""
    unit = next((u for u in data.get("units", []) if f"{u['kind']} {u['location']}" == unit_key), {})
    if "attacker_origin" not in unit:
        by = ""
    elif unit["attacker_origin"]:
        by = f" by the attack from {_location_label(unit['attacker_origin'])}"
    else:
        by = " by a convoyed attack"
    return f"Your {unit_key} was dislodged{by}: retreat to {' or '.join(targets)}, or disband. With no order it is disbanded."


def retreat_duty(data: dict[str, Any]) -> str:
    """The hub's retreat-phase line: one :func:`retreat_context` per unit that can
    retreat, then the :func:`forced_disband_note`; ``""`` when the power has no
    dislodged unit."""
    lines = [retreat_context(data, f"{u['kind']} {u['location']}") for u in orderable_units(data)]
    return "\n".join(x for x in [*lines, forced_disband_note(data)] if x)


def unordered_note(game_id: str, power: str, user_id: str) -> str:
    """BS5: what the power still has no order for this phase, as a line to append
    to an order confirmation (``""`` when nothing is missing or the API can't say).

    Movement: ``No order yet (holds): F NWG``; retreat: ``(disbanded)``;
    adjustment: how many builds or disbands are still unordered and what the
    server does about them. Built from ``legal_orders`` (the units and the
    phase) and the power's pending orders; any failure just omits the line.
    """
    try:
        legal = api_get(f"/games/{game_id}/legal_orders/{power}")
        pending = api_get(f"/games/{game_id}/orders/{power}", telegram_id=user_id).get("orders", [])
    except requests.RequestException:
        return ""
    phase_type = legal.get("phase_type")
    if phase_type == "ADJUSTMENT":
        adj = legal.get("adjustment") or {}
        left = int(adj.get("slots", 0)) - len(pending)
        if left <= 0:
            return ""
        if adj.get("action") == "build":
            return f"{left} build{'s' if left != 1 else ''} not ordered yet: auto-processing waits until every build is ordered or waived (/order WAIVE); at a deadline the unordered ones are waived."
        if adj.get("action") == "disband":
            return (
                f"{left} disband{'s' if left != 1 else ''} not ordered yet: if you send none, the server "
                "chooses them by the civil-disorder rule (farthest from home first)."
            )
        return ""
    keys = [f"{u['kind']} {u['location']}" for u in orderable_units(legal)]
    missing = [k for k in keys if not any(order_is_for_unit(o, k) for o in pending)]
    if not missing:
        return ""
    fate = "disbanded unless you order a retreat" if phase_type == "RETREAT" else "holds"
    line = f"No order yet ({fate}): {', '.join(missing)}"
    if phase_type == "MOVEMENT" and _waits_for_every_unit(game_id, user_id):
        line += ". Auto-processing waits until every unit has an order, so send a hold (H) for any that should stay."
    return line


def _waits_for_every_unit(game_id: str, user_id: str) -> bool:
    """Whether a movement turn is held up by units with no order: auto-process is on
    (it waits for an explicit order for every unit) and no deadline would process it
    anyway. A failed read says no, so the plain line stands."""
    try:
        if not api_get(f"/games/{game_id}/orders_status", telegram_id=user_id).get("auto_process"):
            return False
        return not (api_get(f"/games/{game_id}/deadline") or {}).get("deadline")
    except requests.RequestException:
        return False


def display_order(order: Any) -> str:
    """An order as the bot shows it: a trailing ``VIA`` (the engine's canonical form of
    a convoyed move) reads ``VIA CONVOY``, the words help teaches. Display only."""
    text = str(order)
    return f"{text} CONVOY" if text.endswith(" VIA") else text


def player_error(error: Any) -> str:
    """A rejection's message for a player: the engine's ``parse error: <detail>`` becomes
    a sentence with an example; anything else is shown as sent."""
    text = str(error)
    if text.startswith("parse error:"):
        return f"Couldn't read that order: {text[len('parse error:'):].strip()}. Examples: A PAR - BUR, F BRE H"
    return text


def format_order_results(results: list[dict[str, Any]]) -> str:
    """``✅ A PAR - BUR`` / ``❌ A PAR - MOS  Error: ...`` lines for a
    ``POST /games/set_orders`` response. Shared by the three submission paths
    and by the outbox replayer's delivery report, so a queued submission is
    reported exactly as an immediate one would have been. A build or disband
    that pushed an older one out of the count says so:
    ``✅ BUILD A PAR replaced BUILD F BRE (you may build 1)``. A helper note that
    several orders share (two units retreating to one province) is shown once,
    under the last of them.
    """
    lines = []
    notes = [helper_note_texts(r) for r in results]
    for i, r in enumerate(results):
        if r.get("success"):
            note = f" {r['note']}" if r.get("note") else ""
            # The server's canonical form (coast filled in) when it sent one.
            lines.append(f"✅ {display_order(r.get('stored') or r['order'])}{note}")
        else:
            lines.append(f"❌ {display_order(r['order'])}\n   Error: {player_error(r.get('error'))}")
        later = {text for texts in notes[i + 1:] for text in texts}
        lines.extend(f"   💡 {text}" for text in notes[i] if text not in later)
    return "\n".join(lines)


def helper_note_texts(result: dict[str, Any]) -> list[str]:
    """The order helper's notes (#460) on one ``set_orders`` result, as sentences,
    leaving out one the result's ``note`` already says (the convoy note is both)."""
    shown = {str(result.get("note") or "")}
    out = []
    for n in result.get("notes") or []:
        text = str(n.get("text") or "")
        if text and text not in shown:
            shown.add(text)
            out.append(text[0].upper() + text[1:])
    return out


def walk_helper_notes(game_id: str, walk: dict[str, Any]) -> list[str]:
    """The order helper's notes on a walk's chosen orders before they are submitted:
    ``POST /games/{id}/orders/{power}/notes`` with the picks, merged over the stored
    orders as the walk's submit will be. Any failure just leaves the notes out."""
    orders = [walk["chosen"][s] for s in walk["steps"] if s in walk["chosen"]]
    user_id = walk.get("user_id")
    if not orders or not user_id:
        return []
    try:
        resp = api_post(
            f"/games/{game_id}/orders/{walk['power']}/notes",
            {"orders": orders, "merge": not bool(walk.get("replace")), "telegram_id": str(user_id)},
        )
    except requests.RequestException:
        return []
    if not isinstance(resp, dict):
        return []
    texts: list[str] = []
    for n in [*(n for o in resp.get("orders", []) for n in o.get("notes", [])), *resp.get("notes", [])]:
        text = str(n.get("text") or "")
        if text and text[0].upper() + text[1:] not in texts:
            texts.append(text[0].upper() + text[1:])
    return texts


def _orders_received(
    results: list[dict[str, Any]], game_id: str, power: str, user_id: str, processed: bool = False
) -> str:
    """The confirmation of a submission: the results plus, unless the turn just
    ran, what is still unordered (BS5)."""
    text = "Orders received:\n" + format_order_results(results)
    note = "" if processed else unordered_note(game_id, power, user_id)
    return text + ("\n" + note if note else "")


def _orders_description(game_id: str, power: str, order_list: list[str]) -> str:
    joined = "; ".join(order_list)
    if len(joined) > 80:
        joined = joined[:79] + "…"
    return f"orders for game {game_id} ({power}): {joined}"


def _typed_order_text(message: Any, order_args: list[str], skip: int) -> str:
    """The order text of a ``/order`` message with its line breaks kept. Telegram's
    ``context.args`` is the message split on any whitespace, so orders pasted one per
    line would arrive joined on one line; the message's own text still has them."""
    text = getattr(message, "text", None)
    if isinstance(text, str):
        rest = text.strip()
        for _ in range(1 + skip):  # the command, then the game id
            parts = rest.split(None, 1)
            rest = parts[1] if len(parts) > 1 else ""
        if rest.split() == order_args:
            return rest
    return " ".join(order_args)


async def order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Submit one or more orders, matching docs/TELEGRAM_BOT_COMMANDS.md's
    ``/order [game_id] <order>; <order>; ...``: an optional leading game id,
    then semicolon-separated orders (same split rule as ``/orders``).

    A leading token is treated as the game id only when it's purely
    numeric -- no order string in this grammar starts with a digit (unit
    orders start with the unit letter ``A``/``F``; build/waive/disband
    orders are verb-first: ``BUILD``, ``WAIVE``, ``D``), so this can't
    misparse a legitimate order as carrying a game id.

    Game id omitted: works only when the caller is in exactly one game
    (``resolve_game_and_power`` raises ``GameContextError`` with a
    disambiguation prompt otherwise) -- the "auto-detect your game" behavior
    this command originally had.
    """
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Order submission failed: No user context.")
        return
    user_id = str(user.id)
    args = context.args if context.args is not None else []

    if len(args) < 1:
        await update.message.reply_text(
            "Usage: /orders [game_id] <order>; <order>; ...\n"
            "To list the orders you have given so far, use /myorders.\n\n"
            "Examples:\n"
            "/orders A BER - SIL\n"
            "/orders F KIE - DEN; A MUN S A BER - SIL\n"
            "/orders 2 A BER - SIL\n\n"
            "The game id is only needed for a game other than your current one.\n"
            "Buttons instead: /orderall (every unit) or /selectunit (one unit)."
        )
        return

    game_id_arg: Optional[str] = None
    order_args = args
    if args[0].isdigit():
        game_id_arg = args[0]
        order_args = args[1:]

    order_text = _typed_order_text(update.message, order_args, skip=1 if game_id_arg else 0)
    order_list = [o.strip() for o in re.split(r"[;\n]", order_text) if o.strip()]
    if not order_list:
        await update.message.reply_text("No orders found in your message.")
        return

    try:
        game_id, power = resolve_game_and_power(user_id, game_id_arg)
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"Order error: {e}")
        return

    outcome = api_post_reliable(
        "/games/set_orders",
        {"game_id": game_id, "power": power, "orders": order_list, "telegram_id": user_id, "merge": True},
        chat_id=user.id,
        description=_orders_description(game_id, power, order_list),
    )
    if outcome.status == "queued":
        await update.message.reply_text(queued_reply(outcome))
        return
    if outcome.status == "rejected":
        await update.message.reply_text(f"Order error: {outcome.error}")
        return

    results = (outcome.response or {}).get("results", [])
    if not results:
        await update.message.reply_text("No orders were processed.")
        return
    processed = bool((outcome.response or {}).get("auto_processed"))
    extra = "\n\n⚡ That completed the turn; the results follow." if processed else ""
    await update.message.reply_text(_orders_received(results, game_id, power, user_id, processed=processed) + extra)


async def orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/orders -- the same command as /order (the two used to differ only in
    whether the game id was required)."""
    await order(update, context)


async def myorders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View current orders for the user's active game."""
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Could not retrieve orders: No user context.")
        return
    user_id = str(user.id)
    args = context.args if context.args is not None else []
    game_id_arg = args[0] if args else None

    try:
        game_id, power = resolve_game_and_power(user_id, game_id_arg)
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"Error retrieving orders: {e}")
        return

    await update.message.reply_text(my_orders_text(game_id, power, user_id))


def my_orders_text(game_id: str, power: str, user_id: str) -> str:
    """``power``'s orders so far this phase, as a reply. Shared with the game menu."""
    try:
        result = api_get(f"/games/{game_id}/orders/{power}", telegram_id=user_id)
    except requests.RequestException as e:
        return f"Error retrieving orders: {e}"
    order_list = result.get("orders", [])
    if not order_list:
        return f"You have not submitted any orders in game {game_id} this turn."
    return f"Your orders in game {game_id} ({power}):\n" + "\n".join(display_order(x) for x in order_list)


async def clearorders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Clear orders for the user's active game."""
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Could not clear orders: No user context.")
        return
    user_id = str(user.id)
    args = context.args if context.args is not None else []
    game_id_arg = args[0] if args else None

    try:
        game_id, power = resolve_game_and_power(user_id, game_id_arg)
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"Error clearing orders: {e}")
        return

    # telegram_id must be present: the clear route authenticates the caller
    # by it (vouched for by the X-Bot-Secret header). Without it the request
    # 401s.
    outcome = api_post_reliable(
        f"/games/{game_id}/orders/{power}/clear",
        {"telegram_id": user_id},
        chat_id=user.id,
        description=f"clearing orders for game {game_id} ({power})",
    )
    if outcome.status == "queued":
        await update.message.reply_text(queued_reply(outcome))
        return
    if outcome.status == "rejected":
        await update.message.reply_text(f"Error clearing orders: {outcome.error}")
        return

    await update.message.reply_text("Your orders for this turn have been cleared.")


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /clear command - alias for /clearorders."""
    await clearorders(update, context)


async def orderhistory(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View order history for the user's active game."""
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Could not retrieve order history: No user context.")
        return
    user_id = str(user.id)
    args = context.args if context.args is not None else []
    game_id_arg = args[0] if args else None

    try:
        game_id, _power = resolve_game_and_power(user_id, game_id_arg)
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"Error retrieving order history: {e}")
        return

    await update.message.reply_text(orderhistory_text(game_id))


ORDER_HISTORY_LIMIT = 4000  # under Telegram's 4096-character message cap


def orderhistory_text(game_id: str) -> str:
    """Every processed turn's orders, oldest first (Telegram's 4096-character
    cap keeps the most recent whole turns). Shared with the game menu."""
    try:
        result = api_get(f"/games/{game_id}/orders/history")
    except requests.RequestException as e:
        return f"Error retrieving order history: {e}"
    history = result.get("order_history", {})
    phases = result.get("phases") or {}
    if not history:
        return f"No turns have been processed in game {game_id} yet."
    header = f"Order history for game {game_id}:"
    blocks = []
    for turn in sorted(history.keys(), key=lambda x: int(x)):
        # The phase code (S1901M); the bare turn counter only when none was recorded.
        block = [f"\n{phase_text(phases[turn]) if phases.get(turn) else f'Turn {turn}'}:"]
        for power, power_orders in history[turn].items():
            block.append(f"  {power}:")
            block.extend(f"    {o}" for o in power_orders)
        blocks.append("\n".join(block))
    # Keep the most recent whole turns that fit Telegram's cap, never half a turn.
    omitted = "\n(Earlier turns are left out to fit one message.)"
    kept: list[str] = []
    size = len(header) + len(omitted)
    for block in reversed(blocks):
        if kept and size + len(block) + 1 > ORDER_HISTORY_LIMIT:
            break
        kept.insert(0, block)
        size += len(block) + 1
    if len(kept) < len(blocks):
        return "\n".join([header + omitted, *kept])[:ORDER_HISTORY_LIMIT]
    return "\n".join([header, *kept])[:ORDER_HISTORY_LIMIT]


def unordered_fate(phase: Optional[str]) -> str:
    """What the engine does to a power that gave no orders, by phase code (``S1901M``,
    ``F1901R``, ``W1901A``): the clause of the "process now" warnings (DU1)."""
    kind = (phase or "")[-1:].upper()
    if kind == "R":
        return "their dislodged units will be disbanded"
    if kind == "A":
        return "their builds are waived and any disbands are chosen for them"
    return "their units will hold"


def _you(fate: str) -> str:
    """``unordered_fate``'s clause, said to the power it is about."""
    return fate.replace("their ", "your ").replace(" for them", " for you")


def process_warning_lines(status: dict[str, Any], power: Optional[str]) -> list[str]:
    """What processing now would cost, as a power ``power`` reads it: "you" for its own
    seat, names for the others. Shared by the typed ``/processturn`` and the hub."""
    missing = status.get("missing") or []
    waiting = status.get("waiting") or []
    fate = unordered_fate(status.get("phase"))
    others = [p for p in missing if p != power]
    lines = []
    if power in missing:
        lines.append(f"⚠️ You haven't ordered yet: if you process now, {_you(fate)}.")
    if others:
        lines.append(f"⚠️ Still waiting on: {', '.join(others)}. If you process now, {fate}.")
    if waiting:
        who = ", ".join("you" if p == power else p for p in waiting)
        lines.append(f"✋ {who} asked to wait before the turn is processed.")
    return lines


async def processturn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Process the current turn/phase for a game.

    Checks ``GET /games/{id}/orders_status`` first (the same endpoint
    ``/status`` already uses). ``POST /process_turn`` defaults to
    ``require_all=false``, so if any active power hasn't submitted orders
    yet, processing now would silently turn their units into holds -- this
    asks for explicit confirmation via an inline button instead of doing
    that unannounced.
    """
    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("Process turn failed: No user context.")
        return
    user_id = str(user.id)
    args = context.args if context.args is not None else []

    try:
        game_id, power = resolve_game_and_power(user_id, args[0] if args else None)
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"Process turn error: {e}")
        return

    try:
        orders_status = api_get(f"/games/{game_id}/orders_status", telegram_id=user_id)
    except requests.RequestException:
        orders_status = None

    missing = orders_status.get("missing", []) if orders_status else []
    # Only the game's creator may end a turn early; anyone else is told what
    # will move it on, not offered a button that ends in a refusal.
    try:
        is_creator = any(str(g["game_id"]) == str(game_id) and g.get("is_creator") for g in fetch_user_games(user_id))
    except requests.RequestException:
        is_creator = True  # unknown: let the API decide, as before
    if not is_creator:
        await update.message.reply_text(_turn_moves_on_text(game_id, orders_status, missing))
        return
    # With an empty seat the API refuses the turn whatever is missing (BA6):
    # go straight to it, so the player reads that refusal, not a confirm.
    if (missing or (orders_status or {}).get("waiting")) and not (orders_status or {}).get("unseated"):
        keyboard = [
            [InlineKeyboardButton("✅ Process anyway", callback_data=process_anyway_data(game_id, orders_status))],
            [InlineKeyboardButton("❌ Cancel", callback_data=f"ptcancel|{game_id}")],
        ]
        await update.message.reply_text(
            f"*Not everyone has submitted orders yet for Game {game_id}.*\n\n"
            + "\n".join(process_warning_lines(orders_status or {}, power))
            + "\n\nContinue?",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    await run_process_turn(
        update.message.reply_text, game_id, user_id, (orders_status or {}).get("phase") or None
    )


def _turn_moves_on_text(game_id: str, orders_status: Optional[dict[str, Any]], missing: list[str]) -> str:
    """For a player who may not end the turn early: what will move it on."""
    from .games import format_deadline  # local: games is a sibling command module
    ways = []
    if (orders_status or {}).get("auto_process"):
        ways.append("as soon as every player has sent orders" + (f" (still waiting on {', '.join(missing)})" if missing else ""))
    try:
        deadline = (api_get(f"/games/{game_id}/deadline") or {}).get("deadline")
    except requests.RequestException:
        deadline = None
    if deadline:
        ways.append(f"when the deadline passes, {format_deadline(deadline)}")
    fate = " or ".join(ways) if ways else "when the game's creator processes it: it has no deadline and auto-processing is off"
    return f"Only the game's creator can end a turn early. Game {game_id}'s turn moves on {fate}."


def adjustment_duty(data: dict[str, Any], pending: Optional[list[str]] = None) -> str:
    """What a power owes in an adjustment phase, from its ``legal_orders`` payload:
    "You may build 2 units (free home centres: BRE, MAR)" -- the wording of the turn DM.
    With ``pending`` (its stored orders) and some already given, it says how many of the
    slots are ordered and what is still open (DK3)."""
    adj = data.get("adjustment") or {}
    slots = int(adj.get("slots") or 0)
    if adj.get("action") in (None, "none") or slots <= 0:
        return "You have nothing to order this phase; wait for the other powers."
    units = f"{slots} unit{'' if slots == 1 else 's'}"
    given = [o.strip() for o in pending or [] if o.strip()]
    shown = ", ".join(o.removeprefix("BUILD ").removeprefix("D ") for o in given)
    left = slots - len(given)
    if adj.get("action") == "disband":
        if not given:
            return f"You must disband {units}. With no order, civil disorder picks which."
        tail = "all ordered." if left <= 0 else f"{left} more to order; with no order, civil disorder picks which."
        return f"Disbands: {min(len(given), slots)} of {slots} ordered ({shown}); {tail}"
    sites = list(dict.fromkeys(o.split()[-1].split("/")[0] for o in data.get("orders", []) if o.startswith("BUILD ")))
    if not given:
        return f"You may build {units}" + (f" (free home centres: {', '.join(sites)})" if sites else "") + "."
    taken = {o.split()[-1].split("/")[0] for o in given if o.startswith("BUILD ")}
    free = [x for x in sites if x not in taken]
    if left <= 0:
        return f"Builds: {slots} of {slots} ordered ({shown})."
    tail = f"{left} more to order or waive" + (f" (free home centres: {', '.join(free)})" if free else "")
    return f"Builds: {len(given)} of {slots} ordered ({shown}); {tail}."


def _owed_text(game_id: str, telegram_id: Optional[str]) -> str:
    """What the caller's power owes in the phase now current, from its legal orders."""
    try:
        _gid, power = resolve_game_and_power(telegram_id or "", game_id)
        data = api_get(f"/games/{game_id}/legal_orders/{power}")
    except (GameContextError, requests.RequestException):
        return "Enter your orders."
    name = power.upper()
    units = orderable_units(data)
    if data.get("phase_type") == "ADJUSTMENT":
        adj = data.get("adjustment") or {}
        slots = int(adj.get("slots") or 0)
        if adj.get("action") in (None, "none") or slots <= 0:
            return f"{name} has nothing to build or disband."
        verb = "build" if adj.get("action") == "build" else "disband"
        return f"{name} owes {slots} {verb}{'' if slots == 1 else 's'}."
    if not units:
        return f"{name} has nothing to order this phase."
    what = "retreats" if data.get("phase_type") == "RETREAT" else "orders"
    return f"{name} owes {what} for {len(units)} unit{'' if len(units) == 1 else 's'}."


def process_anyway_data(game_id: str, orders_status: Optional[dict[str, Any]]) -> str:
    """The "Process anyway" button's callback data: ``ptforce|{game_id}|{phase}``.

    The phase is the one the warning was about. A player who presses the
    button after the deadline processed that phase gets the API's 409 instead
    of an adjudication of the next phase, with nobody's orders in it (DD2).
    Without a known phase the button is the bare ``ptforce|{game_id}``.
    """
    phase = (orders_status or {}).get("phase")
    return f"ptforce|{game_id}|{phase}" if phase else f"ptforce|{game_id}"


async def run_process_turn(
    send: Sender, game_id: str, telegram_id: Optional[str] = None, expected_phase: Optional[str] = None
) -> None:
    """Adjudicate ``game_id``'s current phase (``POST /process_turn``) and
    report a short outcome summary.

    ``send`` is any ``async (text, reply_markup=None, parse_mode=None) ->
    None`` callable, so this works from both a plain message reply
    (``processturn``) and a callback-query edit (the "Process anyway"
    confirmation button in ``app.py``).

    The summary is built from ``dislodged``/``contested`` on ``GET
    /games/{id}/state`` -- those are the only per-turn outcome fields that
    exist on this branch. A richer per-order summary (who succeeded, who
    bounced, why) needs the JSON resolution endpoint that's landing on a
    separate branch; until then this is deliberately coarse.
    """
    # The player's telegram id: the server lets only the game's creator end a
    # turn early from Telegram, and answers anyone else with a 403 explaining so.
    try:
        body: dict[str, Any] = {"telegram_id": telegram_id} if telegram_id else {}
        if expected_phase:
            body["expected_phase_code"] = expected_phase
        result = api_post(f"/games/{game_id}/process_turn", body)
    except ApiError as e:
        resp = getattr(e, "response", None)
        if resp is not None and resp.status_code == 409 and resp.headers.get("X-Error-Code") == "phase_moved":
            # The phase the player saw was processed meanwhile: nothing ran.
            await send(
                f"⚠️ {escape_markdown(str(e))}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Game menu", callback_data=f"g|{game_id}|hub")]]),
            )
            return
        await send(f"❌ Process turn error: {escape_markdown(str(e))}")
        return
    except requests.RequestException as e:
        await send(f"❌ Process turn error: {escape_markdown(str(e))}")
        return

    if result.get("status") != "ok":
        error_msg = result.get("detail", "Unknown error")
        await send(f"❌ Failed to process turn: {escape_markdown(str(error_msg))}")
        return

    try:
        game_state = api_get(f"/games/{game_id}/state")
    except requests.RequestException:
        game_state = None

    if not game_state:
        await send("✅ Turn processed successfully!")
        return

    phase = game_state.get("phase", "Unknown")
    status_value = game_state.get("status", "IN_PROGRESS")
    dislodged = game_state.get("dislodged", [])
    contested = game_state.get("contested", [])

    lines = ["✅ *Turn Processed!*", f"📊 Now: {phase_text(phase)}"]

    # The caller gets no DM, so their own results come back in this response.
    own = result.get("results") or []
    if own:
        lines.append("\n" + "\n".join(escape_markdown(str(line)) for line in own))

    if dislodged:
        lines.append("\n💥 *Dislodged:*")
        for d in dislodged:
            unit = d.get("unit", {})
            kind = unit.get("kind", "?")
            loc = unit.get("location", "?")
            power = unit.get("power", "?")
            retreats = d.get("retreats") or []
            fate = f"can retreat to {', '.join(retreats)}" if retreats else "no retreats available (disbanded)"
            lines.append(f"  • {power} {kind} {loc} -- {fate}")

    if contested:
        lines.append("\n⚔️ *Standoffs:* " + ", ".join(contested))

    if status_value == "COMPLETED":
        lines.append(f"\n🏁 *Game Complete!*\n{escape_markdown(game_end_line(game_state) or '')}")
        lines.append("\nView the final map from the game menu.")
        buttons = [
            [InlineKeyboardButton("🗺 Final map", callback_data=f"g|{game_id}|map|n")],
            [InlineKeyboardButton("🎮 Game menu", callback_data=f"g|{game_id}|hub|n")],
        ]
    else:
        lines.append(f"\n🎮 {_owed_text(game_id, telegram_id)}")
        buttons = [
            [
                InlineKeyboardButton("📝 Enter orders", callback_data=f"g|{game_id}|all|n"),
                InlineKeyboardButton("🗺 Map", callback_data=f"g|{game_id}|map|n"),
            ],
            [InlineKeyboardButton("🎮 Game menu", callback_data=f"g|{game_id}|hub|n")],
        ]

    await send("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons), parse_mode='Markdown')


async def viewmap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View the current map for a specific game"""
    from .maps import send_game_map  # Import here to avoid circular dependency

    user = update.effective_user
    if not user or not update.message:
        if update.message:
            await update.message.reply_text("View map failed: No user context.")
        return
    user_id = str(user.id)
    args = context.args if context.args is not None else []

    try:
        # In a group: the group's game, not the one the caller last used in private.
        if in_group(update.effective_chat):
            game_id = group_read_game(update.effective_chat.id, args[0] if args else None)
        else:
            game_id, _power = resolve_game_and_power(user_id, args[0] if args else None)
    except GameContextError as e:
        await update.message.reply_text(e.message)
        return
    except requests.RequestException as e:
        await update.message.reply_text(f"View map error: {e}")
        return

    try:
        await send_game_map(update, context, game_id)
    except (requests.RequestException, TelegramError) as e:
        await update.message.reply_text(f"View map error: {e}")


async def selectunit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show phase-appropriate order choices for the user's units.

    Branches on ``phase_type`` from ``GET /games/{id}/legal_orders/{power}``:
    MOVEMENT and RETREAT both show one button per unit (existing units, or
    dislodged units respectively) leading into ``show_possible_moves``;
    ADJUSTMENT has no "unit to select" step -- build/waive candidates aren't
    tied to an existing unit, and disband candidates are exactly the
    player's units, one order each -- so it presents the flat order list
    directly.
    """
    user = update.effective_user
    if not user:
        if update.message:
            await update.message.reply_text("Select unit failed: No user context.")
        elif update.callback_query:
            await update.callback_query.edit_message_text("Select unit failed: No user context.")
        return
    user_id = str(user.id)
    args = context.args if context.args is not None else []
    game_id_arg = args[0] if args else None

    async def reply_or_edit(
        text: str, reply_markup: Optional[InlineKeyboardMarkup] = None, parse_mode: str = 'Markdown'
    ) -> None:
        """Helper function to handle both message and callback query contexts"""
        if update.message:
            await update.message.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        elif update.callback_query:
            await update.callback_query.edit_message_text(text, reply_markup=reply_markup, parse_mode=parse_mode)

    await show_unit_picker(reply_or_edit, context, user_id, game_id_arg)


async def show_unit_picker(
    reply_or_edit: Sender, context: ContextTypes.DEFAULT_TYPE, user_id: str, game_id_arg: Optional[str]
) -> None:
    """The one-unit flow's first screen (``/selectunit``, and the game menu's
    "One unit" button, which passes its game id -- before the menu existed a
    button that knew the game called ``/selectunit`` without it, which failed
    for anyone in two games)."""
    try:
        game_id, power = resolve_game_and_power(user_id, game_id_arg)
    except GameContextError as e:
        await reply_or_edit(e.message)
        return
    except requests.RequestException as e:
        await reply_or_edit(f"Select unit error: {escape_markdown(str(e))}")
        return
    lobby = _lobby_refusal(game_id, user_id)
    if lobby:
        await reply_or_edit(lobby)
        return

    # Opening the one-unit flow abandons an unfinished /orderall walk: left
    # alive it would turn this flow's Cancel into a Back to the old walk and
    # record its order choices into the walk instead of submitting them.
    _end_walk(context, game_id)

    try:
        data = api_get(f"/games/{game_id}/legal_orders/{power}")
    except requests.RequestException as e:
        await reply_or_edit(f"❌ Could not retrieve legal orders for game {game_id}: {escape_markdown(str(e))}")
        return

    if data.get("eliminated"):
        await reply_or_edit(f"❌ {eliminated_note(power)}.")
        return

    phase_type = data.get("phase_type", "MOVEMENT")

    if phase_type == "ADJUSTMENT":
        adjustment = data.get("adjustment", {})
        flat_orders = data.get("orders", [])
        if adjustment.get("action") in (None, "none") or not flat_orders:
            await reply_or_edit(
                f"✅ No adjustment actions needed for {power} in game {game_id} "
                f"(delta: {adjustment.get('delta', 0)})."
            )
            return
        header = (
            f"🏗️ *Adjustment for {power}* (Game {game_id})\n\n"
            f"{adjustment_duty(data)}\n\nChoose an order:"
        )
        await _present_order_choices(reply_or_edit, context, game_id, header, flat_orders, phase=data.get("phase"))
        return

    units = orderable_units(data)
    if not units:
        label = "retreat" if phase_type == "RETREAT" else "orders"
        auto = forced_disband_note(data)
        await reply_or_edit(auto or f"❌ No units require {label} for {power} in game {game_id}.")
        return

    # Z2: two flows. Most turns a player orders every unit; this is the
    # one-unit flow, so offer the walk-through first.
    keyboard = [[InlineKeyboardButton("📋 Order all units, one by one", callback_data=f"wlk|{game_id}|start")]]
    for u in units:
        key = f"{u['kind']} {u['location']}"
        emoji = "🛡️" if u["kind"] == "A" else "🚢"
        # Name + code, so a new player can tell which unit is which without a
        # province lookup table (G2). `key` stays the callback payload -- it is an
        # `orders_by_unit` key and must round-trip verbatim.
        label = f"{emoji} {u['kind']} {_location_label(u['location'])}"
        keyboard.append([InlineKeyboardButton(label, callback_data=f"selunit|{game_id}|{key}")])
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data=f"cancelunit|{game_id}")])

    phase_header = {
        "MOVEMENT": "Select a unit for orders",
        "RETREAT": "Select a dislodged unit to retreat/disband",
    }.get(phase_type, "Select a unit")

    duty = retreat_duty(data) if phase_type == "RETREAT" else ""
    await reply_or_edit(
        f"🎯 *{phase_header}*\n\n"
        f"📊 Game: {game_id} | Power: {power} | Phase: {phase_text(data.get('phase'))}\n\n"
        + (f"{duty}\n\n" if duty else "")
        + "🛡️ Army | 🚢 Fleet",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def show_possible_moves(
    query: Any, context: ContextTypes.DEFAULT_TYPE, game_id: str, unit_key: str
) -> None:
    """Show a unit's hold/move orders, plus support and convoy sub-menus if any exist.

    ``unit_key`` is exactly an ``orders_by_unit`` key, ``"{kind} {location}"``
    (e.g. ``"F STP/SC"``).

    **Both convoys and supports are pushed into sub-menus rather than listed
    inline**, for the same reason: each is a cross product. A fleet's convoy
    bucket holds one order per (origin, destination) pair; a unit's support
    bucket holds one order per (supported unit, its destination) pair, plus one
    support-hold each. A central army neighbouring several units produces 20-30
    support orders on its own, which used to be rendered as 20-30 one-per-row
    buttons in a single message (G4). Convoys got this treatment first; supports
    were left inline and were the larger of the two.

    What remains at this level is bounded by the board, not by the position:
    one hold, one move per adjacent province (at most ~8), the two sub-menu
    buttons, and cancel.
    """
    async def send(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode='Markdown')

    try:
        user_id = str(query.from_user.id)
        _, power = resolve_game_and_power(user_id, game_id)
    except GameContextError as e:
        await send(e.message)
        return
    except requests.RequestException as e:
        await send(f"❌ Could not resolve your power in game {game_id}: {escape_markdown(str(e))}")
        return

    try:
        data = api_get(f"/games/{game_id}/legal_orders/{power}")
    except requests.RequestException as e:
        await send(f"❌ Could not retrieve legal orders: {escape_markdown(str(e))}")
        return

    bucket = data.get("orders_by_unit", {}).get(unit_key, [])
    if not bucket:
        await send(f"❌ No legal orders found for {unit_key} in game {game_id}.")
        return

    keyboard = _unit_order_keyboard(context, game_id, unit_key, bucket, _own_locations(data), phase=data.get("phase"))
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data=f"cancelunit|{game_id}")])

    emoji = "🛡️" if unit_key.startswith("A ") else "🚢"
    await send(
        f"🎯 *Orders for {emoji} {unit_key}*\n\n📊 Game: {game_id} | Power: {power}\n\nChoose an order:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


def _own_locations(data: dict[str, Any]) -> set[str]:
    """The locations (``"BUL/EC"``) of the ordering power's own units, from a legal-orders view."""
    return {str(u.get("location")) for u in data.get("units", []) if u.get("location")}


def _unit_order_keyboard(
    context: ContextTypes.DEFAULT_TYPE,
    game_id: str,
    unit_key: str,
    bucket: list[str],
    own_locations: Collection[str] = (),
    phase: Optional[str] = None,
) -> list[list[InlineKeyboardButton]]:
    """One unit's order buttons: hold/moves inline, supports and convoys behind
    sub-menus. Caches the inline orders for the ``ord|`` callback. Shared by
    ``/selectunit`` (one order) and ``/orderall`` (every unit in turn).

    Supporting one's own unit is the common case, so each of the player's own
    units this one can support (``own_locations``) gets its own button straight
    into that unit's support choices, ahead of the full "Support options" list.
    Otherwise ``F BLA - RUM`` sat on the first screen while ``F BLA S A GAL -
    RUM`` was two menus down, and a player read that as not on offer. The count
    stays bounded by the board: at most the own units next to this one's reach.
    """
    convoy_orders = [o for o in bucket if _order_verb(o) == "C"]
    support_orders = [o for o in bucket if _order_verb(o) == "S"]
    # Retreats before the disband: the disband is the last resort, not the default.
    direct_orders = sorted(
        (o for o in bucket if _order_verb(o) not in ("C", "S")), key=lambda o: _order_verb(o) == "D"
    )

    keyboard = order_buttons(context, game_id, direct_orders, phase=phase)
    own_targets = sorted({
        t for t in (_support_target(o) for o in support_orders)
        if t in own_locations and t != unit_key.partition(" ")[2]
    })
    for target in own_targets:
        kind = next(o.split()[3] for o in support_orders if _support_target(o) == target)
        keyboard.append(
            [InlineKeyboardButton(
                f"🤝 Support your {kind} {_location_label(target)}",
                callback_data=f"suporig|{game_id}|{unit_key}|{target}",
            )]
        )
    if support_orders:
        keyboard.append(
            [InlineKeyboardButton(
                f"🤝 Support options ({len(support_orders)})",
                callback_data=f"supopt|{game_id}|{unit_key}",
            )]
        )
    if convoy_orders:
        keyboard.append(
            [InlineKeyboardButton("🚢 Convoy options", callback_data=f"cvopt|{game_id}|{unit_key}")]
        )
    return keyboard


# --- /orderall: every unit, one after another, submitted together (Z2) -------
#
# The walk lives in context.user_data[_WALK][game_id]:
#   {"power", "phase", "adjust": bool, "steps": [unit keys | slot labels],
#    "flat": [adjustment orders], "i": current step, "chosen": {step: order},
#    "existing": [adjustment orders already stored], "replace": bool}
# An adjustment walk starts from the power's stored builds/disbands: it walks
# only the slots still free and its submit adds to them (``merge``). Once every
# slot is ordered, "Change them" starts a ``replace`` walk over all the slots,
# whose submit replaces the stored set.
# While a walk is active for a game, an ``ord|`` choice (including from the
# support/convoy sub-menus) is *recorded* for the current step instead of being
# submitted; the summary then submits everything in one request.

_WALK = "order_walk"


def _submenu_exit(context: ContextTypes.DEFAULT_TYPE, game_id: str) -> InlineKeyboardButton:
    """A support/convoy submenu's way out: inside an order walk, Back to the
    unit's step (earlier choices intact); in the one-unit flow, Cancel."""
    if active_walk(context, game_id) is not None:
        return InlineKeyboardButton("⬅️ Back", callback_data=f"wlk|{game_id}|step")
    return InlineKeyboardButton("❌ Cancel", callback_data=f"cancelunit|{game_id}")


def active_walk(context: ContextTypes.DEFAULT_TYPE, game_id: str) -> Optional[dict[str, Any]]:
    return context.user_data.get(_WALK, {}).get(str(game_id))


def _adjustment_site(order: str) -> str:
    """The province a build/disband acts on: ``BUILD F STP/SC`` -> ``STP``,
    ``D A PAR`` -> ``PAR``."""
    return order.split()[-1].split("/")[0]


def _end_walk(context: ContextTypes.DEFAULT_TYPE, game_id: str) -> None:
    context.user_data.get(_WALK, {}).pop(str(game_id), None)
    context.user_data.get("pending_orders", {}).pop(str(game_id), None)


def _lobby_refusal(game_id: str, user_id: str) -> Optional[str]:
    """The "game hasn't started" message for an order entry on a game still
    waiting for players (a stale menu button), else ``None``."""
    try:
        return lobby_text(game_id, api_get(f"/games/{game_id}/orders_status", telegram_id=user_id))
    except requests.RequestException:
        return None


async def start_order_walk(
    send: Sender,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: str,
    game_id_arg: Optional[str],
    replace: bool = False,
) -> None:
    """Begin walking through every unit that must act this phase.

    In an adjustment phase the builds or disbands already ordered (``/order``,
    an earlier walk) are kept: the walk offers only the remaining slots and
    the still-free sites. With every slot ordered it says so and offers to
    change them; ``replace`` is that change, a walk over every slot that
    replaces the stored orders on submit.
    """
    try:
        game_id, power = resolve_game_and_power(user_id, game_id_arg)
    except GameContextError as e:
        await send(e.message)
        return
    lobby = _lobby_refusal(game_id, user_id)
    if lobby:
        await send(lobby)
        return
    try:
        data = api_get(f"/games/{game_id}/legal_orders/{power}")
    except requests.RequestException as e:
        await send(f"❌ Could not retrieve legal orders for game {game_id}: {escape_markdown(str(e))}")
        return

    try:
        ended = game_end_line(api_get(f"/games/{game_id}/state") or {})
    except requests.RequestException:
        ended = None
    if ended:
        await send(f"{game_over_note(game_id)} {ended}.")
        return
    if data.get("eliminated"):
        await send(f"✅ {eliminated_note(power)}.")
        return

    phase_type = data.get("phase_type", "MOVEMENT")
    if phase_type == "ADJUSTMENT":
        adjustment = data.get("adjustment") or {}
        slots = int(adjustment.get("slots") or 0)
        if adjustment.get("action") in (None, "none") or slots <= 0:
            await send(f"✅ {power} has no builds or disbands to make in game {game_id}.")
            return
        noun = "Build" if adjustment.get("action") == "build" else "Disband"
        existing: list[str] = []
        stored: list[str] = []
        try:
            stored = list(api_get(f"/games/{game_id}/orders/{power}", telegram_id=user_id).get("orders", []))
        except requests.RequestException as e:
            if not replace:
                await send(f"❌ Could not retrieve your orders for game {game_id}: {escape_markdown(str(e))}")
                return
        if not replace:
            existing = stored
        if len(existing) >= slots:
            await send(
                f"✅ {power} has already ordered all {slots} {noun.lower()}{'s' if slots != 1 else ''} "
                f"in game {game_id}:\n" + "\n".join(f"• `{o}`" for o in existing)
                + "\n\nTo change them, choose them all again: the new set replaces these.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔄 Change them", callback_data=f"wlk|{game_id}|redo")],
                    [InlineKeyboardButton("🎮 Game menu", callback_data=f"g|{game_id}|hub")],
                ]),
            )
            return
        steps = [f"{noun} {n} of {slots}" for n in range(len(existing) + 1, slots + 1)]
    else:
        existing = []
        stored = []
        steps = [f"{u['kind']} {u['location']}" for u in orderable_units(data)]
        if not steps:
            auto = forced_disband_note(data)
            await send(f"✅ {auto or f'{power} has no units to order in game {game_id} this phase.'}")
            return

    context.user_data.setdefault(_WALK, {})[str(game_id)] = {
        "power": power,
        "phase": data.get("phase"),
        "adjust": phase_type == "ADJUSTMENT",
        "action": (data.get("adjustment") or {}).get("action"),
        "adj_data": {"adjustment": data.get("adjustment"), "orders": list(data.get("orders", []))},
        "prior": stored,
        "steps": steps,
        "flat": list(data.get("orders", [])),
        "i": 0,
        "chosen": {},
        "existing": existing,
        "replace": replace,
        "user_id": str(user_id),
    }
    await show_walk_step(send, context, game_id)


async def show_walk_step(send: Sender, context: ContextTypes.DEFAULT_TYPE, game_id: str) -> None:
    """Show the current step of the walk, or the summary once past the last."""
    walk = active_walk(context, game_id)
    if walk is None:
        await send("⚠️ This order entry has expired. Start again with /orderall.", reply_markup=next_step_keyboard(game_id))
        return
    if walk["i"] >= len(walk["steps"]):
        await _show_walk_summary(send, context, game_id)
        return
    step = walk["steps"][walk["i"]]
    progress = f"{walk['i'] + 1}/{len(walk['steps'])}"
    if walk["adjust"]:
        # A chosen build takes its province: BUILD A BRE and BUILD F BRE cannot
        # both happen (the second is VOID and the build slot silently lost), so
        # after one the other is no longer offered.
        # The current step's own earlier choice (after Back) does not count, so
        # it can be re-picked or changed (STP/SC -> STP/NC).
        # Builds ordered before the walk began hold their sites too.
        taken = {_adjustment_site(o) for s, o in walk["chosen"].items() if s != step and o != "WAIVE"}
        taken |= {_adjustment_site(o) for o in walk.get("existing", []) if o != "WAIVE"}
        options = [o for o in walk["flat"] if o == "WAIVE" or _adjustment_site(o) not in taken]
        keyboard = order_buttons(context, game_id, options, phase=walk["phase"])
        # The duty line follows the walk: sites already chosen are no longer free.
        given = [o for s, o in walk["chosen"].items() if s != step and o != "WAIVE"] + [
            o for o in walk.get("existing", []) if o != "WAIVE"
        ]
        duty = adjustment_duty(walk["adj_data"], given)
        title = f"{'✂️' if walk.get('action') == 'disband' else '🏗️'} *{step}*\n{duty}"
    else:
        try:
            data = api_get(f"/games/{game_id}/legal_orders/{walk['power']}")
        except requests.RequestException as e:
            await send(f"❌ Could not retrieve legal orders: {escape_markdown(str(e))}")
            return
        bucket = data.get("orders_by_unit", {}).get(step, [])
        keyboard = _unit_order_keyboard(context, game_id, step, bucket, _own_locations(data), phase=walk["phase"])
        emoji = "🛡️" if step.startswith("A ") else "🚢"
        title = f"🎯 *Unit {progress}: {emoji} {step}*"
        if data.get("phase_type") == "RETREAT":
            title += f"\n{retreat_context(data, step)}"
    nav = []
    if walk["i"] > 0:
        nav.append(InlineKeyboardButton("⬅️ Back", callback_data=f"wlk|{game_id}|back"))
    # "Waive build" is a build step's skip; a disband step keeps Skip (civil disorder applies).
    if not (walk["adjust"] and walk.get("action") == "build"):
        nav.append(InlineKeyboardButton("⏭ Skip", callback_data=f"wlk|{game_id}|skip"))
    if nav:
        keyboard.append(nav)
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data=f"wlk|{game_id}|cancel")])
    chosen = [f"• `{o}` (ordered earlier)" for o in walk.get("existing", [])]
    chosen += [f"• `{walk['chosen'][s]}`" for s in walk["steps"][: walk["i"]] if s in walk["chosen"]]
    so_far = ("\n\nSo far:\n" + "\n".join(chosen)) if chosen else ""
    await send(
        f"{title}\n📊 Game: {game_id} | Power: {walk['power']}{so_far}\n\nChoose an order:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


def record_walk_choice(context: ContextTypes.DEFAULT_TYPE, game_id: str, order_text: str) -> None:
    """An ``ord|`` pick during a walk: remember it for this step, move on."""
    walk = active_walk(context, game_id)
    if walk is None or walk["i"] >= len(walk["steps"]):
        return
    walk["chosen"][walk["steps"][walk["i"]]] = order_text
    walk["i"] += 1


async def _show_walk_summary(send: Sender, context: ContextTypes.DEFAULT_TYPE, game_id: str) -> None:
    walk = active_walk(context, game_id)
    assert walk is not None
    lines = [f"• `{o}` (ordered earlier, kept)" for o in walk.get("existing", [])]
    for step in walk["steps"]:
        order = walk["chosen"].get(step)
        lines.append(f"• `{order}`" if order else f"• {step}: _skipped_")
    skipped = sum(1 for s in walk["steps"] if s not in walk["chosen"])
    note = ""
    if skipped and walk["adjust"]:
        what = (
            "A skipped build is waived."
            if walk.get("action") == "build"
            else "If you order too few disbands, the server chooses the rest by the civil-disorder rule "
            "(farthest from home first)."
        )
        note = f"\n\nSkipped: {skipped}. {what}"
    elif skipped:
        fate = "it is disbanded" if str(walk["phase"]).endswith("R") else "it holds"
        note = f"\n\nSkipped: {skipped}. A skipped unit keeps any order you sent earlier; with none, {fate}."
    clears = bool(walk.get("replace") and walk.get("prior") and not walk["chosen"])
    if walk.get("replace") and walk.get("prior"):
        # A "Change them" walk is sent with merge=false: nothing ordered
        # earlier survives, a skipped slot included.
        note += "\n\nSubmitting replaces the builds or disbands you ordered earlier"
        note += ", and a skipped slot does not keep its earlier order." if skipped else "."
    helper = walk_helper_notes(game_id, walk)
    if helper:
        note += "\n\n💡 *Before you submit:*\n" + "\n".join(f"• {escape_markdown(t)}" for t in helper)
    count = len(walk["chosen"])
    keyboard = []
    if count:
        keyboard.append([InlineKeyboardButton(f"✅ Submit {count} order{'s' if count != 1 else ''}", callback_data=f"wlk|{game_id}|submit")])
    elif clears:
        noun = "builds" if walk.get("action") == "build" else "disbands"
        note += f"\n\nSubmitting with no {noun} clears the ones you ordered earlier."
        keyboard.append([InlineKeyboardButton(f"✅ Submit with no {noun} (clears earlier orders)", callback_data=f"wlk|{game_id}|submit")])
    keyboard.append([
        InlineKeyboardButton("⬅️ Back", callback_data=f"wlk|{game_id}|back"),
        InlineKeyboardButton("🔄 Start over", callback_data=f"wlk|{game_id}|restart"),
    ])
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data=f"wlk|{game_id}|cancel")])
    await send(
        f"📋 *Your orders for game {game_id}* ({walk['power']}, {phase_label(walk['phase'])})\n\n" + "\n".join(lines) + note,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def submit_order_walk(send: Sender, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: str, game_id: str) -> None:
    """Submit every order chosen in the walk, in one request."""
    walk = active_walk(context, game_id)
    clearing = bool(walk and not walk["chosen"] and walk.get("replace") and walk.get("prior"))
    if walk is None or (not walk["chosen"] and not clearing):
        await send("⚠️ Nothing to submit. Start again with /orderall.", reply_markup=next_step_keyboard(game_id))
        return
    try:
        phase_now = (api_get(f"/games/{game_id}/state") or {}).get("phase")
    except requests.RequestException:
        phase_now = walk["phase"]  # unreachable: let the queue carry it; the server refuses stale orders
    if phase_now != walk["phase"]:
        _end_walk(context, game_id)
        await send(
            f"⏰ Game {game_id} moved on to {phase_text(phase_now)} while you were choosing, so these orders "
            f"no longer apply. Start again with /orderall {game_id}.",
            reply_markup=next_step_keyboard(game_id),
        )
        return
    order_list = [walk["chosen"][s] for s in walk["steps"] if s in walk["chosen"]]
    power = walk["power"]
    if clearing:
        _end_walk(context, game_id)
        cleared = api_post_reliable(
            f"/games/{game_id}/orders/{power}/clear",
            {"telegram_id": user_id, "expected_phase_code": walk["phase"]},
            chat_id=chat_id,
            description=f"clearing orders for game {game_id} ({power})",
        )
        if cleared.status == "queued":
            await send(escape_markdown(queued_reply(cleared)), reply_markup=next_step_keyboard(game_id))
        elif cleared.status == "rejected":
            await send(f"❌ Error clearing orders: {escape_markdown(str(cleared.error))}", reply_markup=next_step_keyboard(game_id))
        else:
            await send(
                "✅ Your earlier builds or disbands are cleared; nothing is ordered for this phase.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎮 Game menu", callback_data=f"g|{game_id}|hub")]]),
            )
        return
    # A "Change them" walk sends the whole new set, replacing the stored one;
    # every other walk adds to what is stored.
    merge = not bool(walk.get("replace"))
    _end_walk(context, game_id)
    outcome = api_post_reliable(
        "/games/set_orders",
        {
            "game_id": game_id,
            "power": power,
            "orders": order_list,
            "telegram_id": user_id,
            "merge": merge,
            "expected_phase_code": walk["phase"],
        },
        chat_id=chat_id,
        description=_orders_description(game_id, power, order_list),
    )
    if outcome.status == "queued":
        await send(escape_markdown(queued_reply(outcome)), reply_markup=next_step_keyboard(game_id))
        return
    if outcome.status == "rejected":
        await send(f"❌ Error submitting orders: {escape_markdown(str(outcome.error))}", reply_markup=next_step_keyboard(game_id))
        return
    results = (outcome.response or {}).get("results", [])
    extra = ""
    if (outcome.response or {}).get("auto_processed"):
        extra = "\n\n⚡ That completed the turn; the results follow."
    await send(
        escape_markdown(_orders_received(results, game_id, power, user_id, processed=bool(extra))) + extra,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📋 My orders", callback_data=f"g|{game_id}|view"),
            InlineKeyboardButton("🎮 Game menu", callback_data=f"g|{game_id}|hub"),
        ]]),
    )


async def handle_walk_action(query: Any, context: ContextTypes.DEFAULT_TYPE, game_id: str, action: str) -> None:
    """``wlk|{game_id}|{action}`` buttons: back, skip, submit, restart, cancel."""
    async def send(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode='Markdown')

    user_id = str(query.from_user.id)
    if action in ("start", "redo"):
        await start_order_walk(send, context, user_id, game_id, replace=action == "redo")
        return
    walk = active_walk(context, game_id)
    if walk is None:
        await send("⚠️ This order entry has expired. Start again with /orderall.", reply_markup=next_step_keyboard(game_id))
        return
    if action == "cancel":
        _end_walk(context, game_id)
        await send(f"❌ Order entry cancelled for game {game_id}. Nothing was submitted.", reply_markup=next_step_keyboard(game_id))
    elif action == "step":
        await show_walk_step(send, context, game_id)
    elif action == "back":
        walk["i"] = max(0, walk["i"] - 1)
        await show_walk_step(send, context, game_id)
    elif action == "skip":
        if walk["i"] < len(walk["steps"]):
            walk["chosen"].pop(walk["steps"][walk["i"]], None)
            walk["i"] += 1
        await show_walk_step(send, context, game_id)
    elif action == "restart":
        await start_order_walk(send, context, user_id, game_id, replace=bool(walk.get("replace")))
    elif action == "submit":
        await submit_order_walk(send, context, query.from_user.id, user_id, game_id)


async def orderall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/orderall [game_id] -- order every unit, one after another, then submit together."""
    user = update.effective_user
    if not user or not update.message:
        return
    message = update.message

    async def send(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
        await message.reply_text(text, reply_markup=reply_markup, parse_mode='Markdown')

    args = context.args or []
    await start_order_walk(send, context, str(user.id), args[0] if args else None)


def _support_target(order_str: str) -> str:
    """The province being supported, from a support order string.

    ``"A BER S A MUN - KIE".split()`` -> ``["A","BER","S","A","MUN","-","KIE"]``,
    so the supported unit's province is index 4 -- the same index the convoy
    helpers use for the convoyed army's origin, because both grammars put the
    *other* unit's kind at 3 and its location at 4. A split-coast supported
    fleet keeps its coast here (``"BUL/SC"``); that is correct, since the
    order string must round-trip verbatim.
    """
    parts = order_str.split()
    return parts[4] if len(parts) > 4 else ""


def _support_label(order_str: str) -> str:
    """Second-level support button label: what this order does to the target.

    Once the supported province is fixed, the only remaining choice is "hold"
    versus one of its moves, so the label shows just that rather than repeating
    the full order text. Support-hold (``A BER S A MUN``, 5 tokens) and
    support-move (``A BER S A MUN - KIE``, 7 tokens) are deliberately rendered
    differently -- they are different orders and must not read as duplicates.
    """
    parts = order_str.split()
    if len(parts) > 6:
        return f"➡️ supports move to {_location_label(parts[6])}"
    return "🛡️ supports holding"


async def show_support_options(
    query: Any, context: ContextTypes.DEFAULT_TYPE, game_id: str, unit_key: str
) -> None:
    """Show the distinct units this unit can support, grouped by their province.

    First level of the support sub-menu, mirroring ``show_convoy_options``: the
    bucket contains one fully-formed order per (supported unit, destination)
    pair plus a support-hold per unit, so grouping by the supported province
    turns a 20-30 button list into one button per neighbour. The callback
    (``suporig|{game_id}|{unit_key}|{target}``) carries only short province
    codes, never order text, which is what keeps it inside Telegram's 64-byte
    ``callback_data`` cap.
    """
    async def send(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode='Markdown')

    try:
        user_id = str(query.from_user.id)
        _, power = resolve_game_and_power(user_id, game_id)
    except GameContextError as e:
        await send(e.message)
        return
    except requests.RequestException as e:
        await send(f"❌ Could not resolve your power in game {game_id}: {escape_markdown(str(e))}")
        return

    try:
        data = api_get(f"/games/{game_id}/legal_orders/{power}")
    except requests.RequestException as e:
        await send(f"❌ Could not retrieve legal orders: {escape_markdown(str(e))}")
        return

    bucket = data.get("orders_by_unit", {}).get(unit_key, [])
    support_orders = [o for o in bucket if _order_verb(o) == "S"]
    if not support_orders:
        await send(f"❌ No support options found for {unit_key} in game {game_id}.")
        return

    targets = sorted({t for t in (_support_target(o) for o in support_orders) if t})
    keyboard = [
        [InlineKeyboardButton(
            f"🎯 {_location_label(target)}",
            callback_data=f"suporig|{game_id}|{unit_key}|{target}",
        )]
        for target in targets
    ]
    keyboard.append([_submenu_exit(context, game_id)])

    emoji = "🛡️" if unit_key.startswith("A ") else "🚢"
    await send(
        f"🤝 *Support with {emoji} {unit_key}: choose the unit to support*\n\n"
        f"📊 Game: {game_id} | Power: {power}",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def show_support_choices(
    query: Any, context: ContextTypes.DEFAULT_TYPE, game_id: str, unit_key: str, target: str
) -> None:
    """Show the support orders available against the unit standing at ``target``.

    Second level. Bounded by the target's own adjacency: one support-hold plus
    one support-move per province it can reach, so no third level is needed --
    but hold and move are labelled distinctly (`_support_label`), because
    "support A MUN to hold" and "support A MUN - KIE" are different orders a
    player picks between, and rendering them identically would rebuild the
    original problem one level down.
    """
    async def send(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode='Markdown')

    try:
        user_id = str(query.from_user.id)
        _, power = resolve_game_and_power(user_id, game_id)
    except GameContextError as e:
        await send(e.message)
        return
    except requests.RequestException as e:
        await send(f"❌ Could not resolve your power in game {game_id}: {escape_markdown(str(e))}")
        return

    try:
        data = api_get(f"/games/{game_id}/legal_orders/{power}")
    except requests.RequestException as e:
        await send(f"❌ Could not retrieve legal orders: {escape_markdown(str(e))}")
        return

    bucket = data.get("orders_by_unit", {}).get(unit_key, [])
    target_orders = [
        o for o in bucket if _order_verb(o) == "S" and _support_target(o) == target
    ]
    if not target_orders:
        await send(f"❌ No support options found for {unit_key} → {target}.")
        return

    # Hold-support first, then moves in destination order, so the list reads
    # predictably rather than in whatever order legal_orders enumerated it.
    target_orders.sort(key=lambda o: (len(o.split()) > 6, o.split()[6:]))

    keyboard = order_buttons(context, game_id, target_orders, label=_support_label, phase=data.get("phase"))
    keyboard.append([_submenu_exit(context, game_id)])

    await send(
        f"🤝 *{unit_key} supports {target}*\n\n📊 Game: {game_id}\n\nChoose what to support:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def show_convoy_options(
    query: Any, context: ContextTypes.DEFAULT_TYPE, game_id: str, unit_key: str
) -> None:
    """Show the distinct armies a fleet can convoy (grouped by origin province).

    A fleet's convoy bucket already contains one fully-formed order string
    per (origin, destination) pair; this groups them by origin so the user
    picks an army first, then a destination (``show_convoy_destinations``),
    instead of facing every pair in one long list. The intermediate
    callback (``cvorig|{game_id}|{unit_key}|{origin}``) carries only short
    province codes, never order text.
    """
    async def send(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode='Markdown')

    try:
        user_id = str(query.from_user.id)
        _, power = resolve_game_and_power(user_id, game_id)
    except GameContextError as e:
        await send(e.message)
        return
    except requests.RequestException as e:
        await send(f"❌ Could not resolve your power in game {game_id}: {escape_markdown(str(e))}")
        return

    try:
        data = api_get(f"/games/{game_id}/legal_orders/{power}")
    except requests.RequestException as e:
        await send(f"❌ Could not retrieve legal orders: {escape_markdown(str(e))}")
        return

    bucket = data.get("orders_by_unit", {}).get(unit_key, [])
    convoy_orders = [o for o in bucket if _order_verb(o) == "C"]
    if not convoy_orders:
        await send(f"❌ No convoy options found for {unit_key} in game {game_id}.")
        return

    # "F NTH C A LON - BEL".split() -> ["F","NTH","C","A","LON","-","BEL"]; origin province is index 4.
    origins = sorted({o.split()[4] for o in convoy_orders if len(o.split()) > 4})
    keyboard = [
        [InlineKeyboardButton(
            f"🪖 {_location_label(origin)}",
            callback_data=f"cvorig|{game_id}|{unit_key}|{origin}",
        )]
        for origin in origins
    ]
    keyboard.append([_submenu_exit(context, game_id)])

    await send(
        f"🚢 *Convoy via {unit_key}: choose the army to move*\n\n📊 Game: {game_id}",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def show_convoy_destinations(
    query: Any, context: ContextTypes.DEFAULT_TYPE, game_id: str, unit_key: str, origin: str
) -> None:
    """Show destination choices for convoying the army standing at ``origin``."""
    async def send(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode='Markdown')

    try:
        user_id = str(query.from_user.id)
        _, power = resolve_game_and_power(user_id, game_id)
    except GameContextError as e:
        await send(e.message)
        return
    except requests.RequestException as e:
        await send(f"❌ Could not resolve your power in game {game_id}: {escape_markdown(str(e))}")
        return

    try:
        data = api_get(f"/games/{game_id}/legal_orders/{power}")
    except requests.RequestException as e:
        await send(f"❌ Could not retrieve legal orders: {escape_markdown(str(e))}")
        return

    bucket = data.get("orders_by_unit", {}).get(unit_key, [])
    dest_orders = [
        o for o in bucket
        if _order_verb(o) == "C" and len(o.split()) > 4 and o.split()[4] == origin
    ]
    if not dest_orders:
        await send(f"❌ No convoy destinations found for {unit_key} → {origin}.")
        return

    await _present_order_choices(
        send, context, game_id, f"🚢 *Convoy {origin} via {unit_key}*\n\nChoose destination:", dest_orders,
        phase=data.get("phase"),
    )


async def submit_interactive_order(query: Any, game_id: str, order_text: str, phase: Optional[str] = None) -> None:
    """Submit an order string chosen through the interactive selection flow.

    ``order_text`` is always a canonical string that came straight from
    ``legal_orders`` (or, for the ``ord|`` callback path, was cached
    verbatim from it) -- it is posted as-is. The pre-rewrite version ran
    user-typed strings through a local province-name normalizer that would
    have mangled verb-first strings like ``WAIVE``/``BUILD F BRE``/``D A
    PAR``; that normalizer is gone (v2.7.24) and the server's single order
    grammar (``engine.orders.parser``) now resolves aliases for every order,
    typed or generated, via ``MapData.aliases``.

    ``phase`` is the phase the menu was built for (``menu_phase``); the order
    is pinned to it, so a menu tapped after the turn moved on is refused (EF1)
    rather than stored for the next phase.
    """
    try:
        user_id = str(query.from_user.id)
        _, power = resolve_game_and_power(user_id, game_id)
    except GameContextError as e:
        await query.edit_message_text(e.message)
        return
    except requests.RequestException as e:
        await query.edit_message_text(f"❌ Could not resolve your power in game {game_id}: {e}")
        return

    # A build or disband at a site already ordered replaces it without the server
    # saying so (the count is not exceeded); say it here.
    replaced_here = ""
    if order_text.startswith(("BUILD ", "D ")):
        try:
            stored = api_get(f"/games/{game_id}/orders/{power}", telegram_id=user_id).get("orders", [])
        except requests.RequestException:
            stored = []
        site = _adjustment_site(order_text)
        for old in stored:
            if old != order_text and old != "WAIVE" and old.startswith(("BUILD ", "D ")) and _adjustment_site(old) == site:
                replaced_here = f"replaced {old}"
                break
    payload: dict[str, Any] = {"game_id": game_id, "power": power, "orders": [order_text], "telegram_id": user_id, "merge": True}
    if phase:
        payload["expected_phase_code"] = phase
    outcome = api_post_reliable(
        "/games/set_orders",
        payload,
        chat_id=query.from_user.id,
        description=_orders_description(game_id, power, [order_text]),
    )
    next_steps = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎯 Another unit", callback_data=f"g|{game_id}|one"),
         InlineKeyboardButton("📋 My orders", callback_data=f"g|{game_id}|view")],
        [InlineKeyboardButton("🎮 Game menu", callback_data=f"g|{game_id}|hub")],
    ])
    if outcome.status == "queued":
        await query.edit_message_text(queued_reply(outcome), reply_markup=next_steps)
        return
    if outcome.status == "rejected":
        await query.edit_message_text(f"❌ Error submitting order: {outcome.error}", reply_markup=next_steps)
        return

    results = (outcome.response or {}).get("results", [])
    if results and results[0]["success"]:
        extra = ""
        note = results[0].get("note") or replaced_here
        if note:
            # A build or disband past the count (or at the same site) pushed an older one out.
            extra += f"\n↩️ This {escape_markdown(note)}"
        extra += "".join(f"\n💡 {escape_markdown(t)}" for t in helper_note_texts(results[0]))
        if (outcome.response or {}).get("auto_processed"):
            extra += "\n\n⚡ That completed the turn; the results follow."
        await query.edit_message_text(
            f"✅ *Order submitted:* `{display_order(results[0].get('stored') or order_text)}`\n🎮 Game {game_id} · {power}{extra}",
            reply_markup=next_steps,
            parse_mode='Markdown'
        )
    else:
        error_msg = player_error(results[0].get("error")) if results else "Unknown error"
        await query.edit_message_text(
            f"❌ *Order Failed*\n\n"
            f"📋 Order: `{display_order(order_text)}`\n"
            f"❌ Error: {escape_markdown(error_msg)}"
            + "".join(f"\n💡 {escape_markdown(t)}" for t in (helper_note_texts(results[0]) if results else [])),
            reply_markup=next_steps,
            parse_mode='Markdown'
        )
