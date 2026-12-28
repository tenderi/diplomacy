"""Order management API routes (new engine).

Orders are validated by the engine and stored per power in ``games.pending_orders``
via ``GameService``; they are consumed and cleared when the turn is processed.
"""
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Body, Depends, Header
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from typing import Any, Dict, List, Optional

from .auth import get_current_user_optional, resolve_user_or_telegram, http_bearer, require_game_reader
from ..client_timestamp import FUTURE_TOLERANCE, normalize_client_timestamp
from .. import shared as api_shared
from ...response_cache import invalidate_cache
from ..shared import db_service, game_service, is_bot_secret
from persistence.database import utcnow_naive
from server.game_service import GameOverError, OrderError, StaleGameError

router = APIRouter()


class SetOrdersRequest(BaseModel):
    """Request model for submitting orders for a power in a game."""
    game_id: str
    power: str
    orders: list[str]
    telegram_id: Optional[str] = None  # Optional when using Bearer token (browser)
    # When the player composed these orders (ISO-8601 UTC). The bot sends it on
    # every submission; see ``_refuse_if_stale``.
    client_timestamp: Optional[datetime] = None
    # Add to this power's orders (a new order for a unit replaces its old one)
    # instead of replacing them all. The bot always sends true: it submits
    # orders one at a time. The web client sends the full set and omits it.
    merge: bool = False
    # The phase these orders were composed for (``"S1901M"``). When the game is
    # in another phase -- or moves on before the orders are written -- the
    # request is refused with 409 (``X-Error-Code: phase_moved``) and nothing
    # is stored. Absent: the orders are for whatever phase is current.
    expected_phase_code: Optional[str] = None


def _phase_moved_detail(seen: str, now: Optional[str], *, clearing: bool = False) -> str:
    """The player-facing 409 for orders composed for a phase that has passed (EF1)."""
    where = f"has moved on to {api_shared.phase_label(now)}" if now else "has moved on"
    if clearing:
        return f"The game {where}; nothing was cleared. Check the new board."
    return (
        f"The game {where}; these orders were for {api_shared.phase_label(seen)} "
        f"and were not saved. Check the new board and submit again."
    )


def _phase_moved(game_id: str, seen: str, *, clearing: bool = False) -> HTTPException:
    view = game_service.view(game_id)
    now = str(view["phase"]) if view else None
    return HTTPException(
        status_code=409,
        detail=_phase_moved_detail(seen, now, clearing=clearing),
        headers={"X-Error-Code": "phase_moved"},
    )


def _refuse_if_phase_moved(game_id: str, expected_phase_code: Optional[str], *, clearing: bool = False) -> None:
    """Refuse early, on a plain read, a write pinned to a phase that has passed.

    Only the fast path: the write itself is pinned on the locked row
    (``GameService.submit_orders`` / ``clear_orders``), which is what catches a
    turn processed after this read."""
    if expected_phase_code is None:
        return
    game = game_service.load(game_id)
    if game is not None and game.state.phase_name != expected_phase_code:
        raise _phase_moved(game_id, expected_phase_code, clearing=clearing)


def _refuse_if_stale(game_id: str, client_timestamp: Optional[datetime]) -> None:
    """Refuse an order write composed before the current phase began.

    The bot queues order submissions while the API is unreachable and
    replays them later. If the deadline passed in between, the turn was
    adjudicated without those orders, and replaying them now would submit
    last phase's intentions against this phase's board -- most would fail
    validation on a moved unit, but a hold or a support for a unit that
    stayed put would be silently accepted for a turn the player never saw.

    So: if the request carries a ``client_timestamp`` older than
    ``games.phase_started_at``, reject it with 409 and a message the bot can
    show verbatim. The player loses nothing silently -- they are told exactly
    which orders did not make it and why. Requests without a timestamp (the
    browser, older clients) are unaffected, as are games whose
    ``phase_started_at`` is still NULL (created before the column existed).
    """
    if client_timestamp is None:
        return
    # ``normalize_client_timestamp`` pulls a far-future value back to *now*,
    # which would pass the check below as "fresh": a client could replay last
    # phase's orders stamped with a date in the future. Refuse it first.
    raw = client_timestamp
    if raw.tzinfo is not None:
        raw = raw.astimezone(timezone.utc).replace(tzinfo=None)
    if raw > utcnow_naive() + FUTURE_TOLERANCE:
        raise HTTPException(
            status_code=422,
            detail=(
                f"client_timestamp {raw:%Y-%m-%d %H:%M} UTC is in the future (the server clock "
                f"allows at most {int(FUTURE_TOLERANCE.total_seconds() // 60)} minutes of skew). "
                f"These orders were NOT applied -- check your device clock and submit again."
            ),
        )
    composed_at = normalize_client_timestamp(client_timestamp)
    row = db_service.get_game_by_game_id(game_id)
    started = getattr(row, "phase_started_at", None) if row is not None else None
    if started is None or composed_at >= started:
        return
    raise HTTPException(
        status_code=409,
        detail=(
            f"These orders were composed at {composed_at:%Y-%m-%d %H:%M} UTC, but the "
            f"turn was processed at {started:%Y-%m-%d %H:%M} UTC and game {game_id} is "
            f"now in {api_shared.phase_label(str(getattr(row, 'phase_code', '?')))} "
            f"({getattr(row, 'phase_code', '?')}). They were NOT applied -- "
            f"check the new board and submit fresh orders."
        ),
    )


def _authorize_power(credentials, game_id: str, power: str, telegram_id, bot_secret, *, write: bool = True):
    """Resolve the caller and confirm they hold ``power`` in ``game_id``.

    ``write`` (the default) is an act as the power -- orders, votes, flags --
    which the DAIDE listener's game refuses (``refuse_if_daide``, DD2)."""
    user = resolve_user_or_telegram(credentials, telegram_id, bot_secret=bot_secret)
    if not game_service.exists(game_id):
        raise HTTPException(status_code=404, detail=f"Game {game_id} not found")
    if write:
        api_shared.refuse_if_daide(game_id)
    player = db_service.get_player_by_game_id_and_power(game_id=game_id, power=power)
    if player is None:
        raise HTTPException(status_code=404, detail="Player not found")
    # A vacated seat (after /quit) has user_id NULL: nobody is authorized for it
    # until someone takes it over with /replace.
    if player.user_id is None or int(player.user_id) != int(user.id):  # type: ignore
        raise HTTPException(status_code=403, detail="You are not authorized to act for this power.")
    return user, player


@router.post("/games/set_orders")
def set_orders(
    req: SetOrdersRequest,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Submit orders for a power. Only the assigned user may submit.

    Returns per-order validation results ``{order, success, error, replaced,
    note, notes}``: ``replaced`` lists the stored adjustment orders a merged order
    pushed out of the power's build/disband count (``[]`` otherwise), and
    ``note`` says so in a sentence (``"replaced BUILD F BRE (you may build
    1)"``) or is ``null``. ``stored`` is the canonical form kept for an accepted
    order (``F SPA R POR`` is stored ``F SPA/SC R POR``), ``null`` for a refused one.
    ``notes`` are the order helper's notes for that order (``server.order_notes``:
    ``{kind, code, text}``, why it is impossible or what it depends on), and the
    top-level ``notes`` those about the power's whole stored order set (units
    left without an order) -- computed from the board and this power's own
    orders only.
    """
    _authorize_power(credentials, str(req.game_id), req.power, req.telegram_id, x_bot_secret)
    if not any(o.strip() for o in req.orders):
        raise HTTPException(status_code=400, detail="No orders given: send at least one order.")
    api_shared.require_started(str(req.game_id))
    _refuse_if_phase_moved(str(req.game_id), req.expected_phase_code)
    # A conceded (or wiped-out) power has no unit to order: a 409 like its
    # other actions, not a 200 listing "no unit at ..." per order.
    api_shared.require_not_eliminated(str(req.game_id), req.power, "it can no longer submit orders")
    _refuse_if_stale(str(req.game_id), req.client_timestamp)
    try:
        raw = game_service.submit_orders(
            str(req.game_id), req.power, req.orders, merge=req.merge, expected_phase_code=req.expected_phase_code
        )
    except GameOverError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except StaleGameError as e:
        if req.expected_phase_code is not None:
            raise _phase_moved(str(req.game_id), req.expected_phase_code) from e
        # The turn was processed while these orders were being checked: they
        # were validated against a board that is gone, so none were stored.
        raise HTTPException(
            status_code=409,
            detail=f"The turn was processed while your orders were being submitted; none were applied. "
            f"Check the new board and submit again. ({e})",
        ) from e
    results = [
        {
            "order": r["order"],
            "success": r["ok"],
            "error": r["reason"],
            "replaced": r.get("replaced", []),
            "note": r.get("note"),
            "stored": r.get("stored"),
            "superseded_by": r.get("superseded_by"),
            "notes": r.get("notes", []),
        }
        for r in raw
    ]
    set_notes = game_service.order_notes(str(req.game_id), req.power)["notes"]
    invalidate_cache(f"games/{req.game_id}")  # harmless: /state carries no pending orders; drops the games/{id} entries
    # W10: these may have been the last orders the turn was waiting for.
    processed = api_shared.maybe_auto_process(str(req.game_id))
    return {"results": results, "notes": set_notes, "auto_processed": processed}


class OrderNotesRequest(BaseModel):
    """A draft to explain: ``orders`` (``null``: the stored ones), and whether
    they are laid over the stored orders (``merge``, as the bot submits) or are
    the whole set (the web form)."""
    orders: Optional[list[str]] = None
    merge: bool = False
    telegram_id: Optional[str] = None


@router.post("/games/{game_id}/orders/{power}/notes")
def get_order_notes(
    game_id: str,
    power: str,
    req: OrderNotesRequest = Body(...),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """The order helper's notes for a power's own orders, before submitting.

    Only the assigned user may ask (the draft and the stored orders are theirs).
    Stores nothing. Returns ``{power, orders: [{order, ok, notes}], notes}``:
    ``notes`` are ``{kind, code, text}`` (``server.order_notes``), per order and
    for the set as a whole, computed from the board and this power's own
    orders only -- never another power's pending orders.
    """
    _, player = _authorize_power(credentials, game_id, power, req.telegram_id, x_bot_secret, write=False)
    try:
        notes = game_service.order_notes(game_id, player.power_name, req.orders, merge=req.merge)
    except OrderError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return {"power": player.power_name, **notes}


@router.get("/games/{game_id}/orders", dependencies=[Depends(require_game_reader)])
def get_orders(
    game_id: str,
    telegram_id: Optional[str] = None,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> List[Dict[str, Any]]:
    """Current-turn pending orders; authenticated users see only their own power.

    Accepts a Bearer token (browser) or a ``telegram_id`` query param with the bot
    secret in the ``X-Bot-Secret`` header (Telegram bot; never a query param, which
    would land in access logs) — same pattern as ``GET /games/{game_id}/messages``.
    """
    pending = game_service.pending_orders_view(game_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Game not found")
    user = get_current_user_optional(credentials)
    if user is None and telegram_id and is_bot_secret(x_bot_secret):
        user = db_service.get_user_by_telegram_id(telegram_id)
    if user is None:
        return []
    player = db_service.get_player_by_game_id_and_user_id(game_id=int(game_id), user_id=int(user.id))
    if player is None:
        return []
    power = player.power_name
    return [
        {"player_id": player.id, "power": power, "order": o}
        for o in pending.get(power, [])
    ]


@router.get("/games/{game_id}/orders/history", dependencies=[Depends(require_game_reader)])
def get_order_history(game_id: str) -> Dict[str, Any]:
    """Per-turn history of submitted orders, ``{turn: {power: [order_str]}}``, and
    ``phases``, ``{turn: phase_code}`` -- the phase each of those turns was (the
    phase code of the snapshot taken when it began; the opening phase for a turn 0
    with no snapshot). A turn with no recorded snapshot has no ``phases`` entry.

    Accumulated by ``process_turn`` (the ``GameState`` snapshot itself does not retain
    past orders); empty until the first turn is processed."""
    row = db_service.get_game_by_game_id(game_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Game not found")
    history = game_service.order_history(game_id)
    phases: Dict[str, str] = {"0": str(game_service.opening_snapshot()["phase_code"])}
    # Oldest first, so a later snapshot of the same turn (e.g. after a restore) wins.
    for snap in sorted(db_service.get_game_snapshots_by_game_id(int(row.id)), key=lambda s: s.id):
        phases[str(snap.turn_number)] = str(snap.phase_code)
    return {
        "game_id": game_id,
        "order_history": history,
        "phases": {turn: phases[turn] for turn in history if turn in phases},
    }


@router.get("/games/{game_id}/orders/{power}", dependencies=[Depends(require_game_reader)])
def get_orders_for_power(
    game_id: str,
    power: str,
    telegram_id: Optional[str] = None,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Current pending orders for a power. Only the assigned user may view them.

    Accepts a Bearer token (browser) or a ``telegram_id`` query param with the bot
    secret in the ``X-Bot-Secret`` header (Telegram bot; never a query param, which
    would land in access logs) — same pattern as ``GET /games/{game_id}/messages``.
    """
    pending = game_service.pending_orders_view(game_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Game not found")
    user = get_current_user_optional(credentials)
    if user is None and telegram_id and is_bot_secret(x_bot_secret):
        user = db_service.get_user_by_telegram_id(telegram_id)
    player = db_service.get_player_by_game_id_and_power(game_id=game_id, power=power)
    if player is None:
        raise HTTPException(status_code=404, detail="Player not found")
    holder = getattr(player, "user_id", None)
    if user is None or holder is None or int(holder) != int(user.id):
        raise HTTPException(status_code=403, detail="You are not authorized to view orders for this power.")
    # The seat's own name: a request for "france" answers for FRANCE.
    return {"power": player.power_name, "orders": pending.get(player.power_name, [])}


class ClearOrdersRequest(BaseModel):
    telegram_id: Optional[str] = None
    client_timestamp: Optional[datetime] = None
    # The phase whose orders to clear; as ``SetOrdersRequest.expected_phase_code``.
    expected_phase_code: Optional[str] = None


@router.post("/games/{game_id}/orders/{power}/clear")
def clear_orders_for_power(
    game_id: int,
    power: str,
    req: ClearOrdersRequest = Body(...),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(http_bearer),
    x_bot_secret: Optional[str] = Header(None),
) -> Dict[str, str]:
    """Clear a power's pending orders. Only the assigned user may clear them."""
    _authorize_power(credentials, str(game_id), power, req.telegram_id, x_bot_secret)
    try:
        game_service.require_active(str(game_id), "no further orders are accepted")
    except GameOverError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    # A queued "clear" that arrives after the phase moved on would wipe orders
    # the player entered for the *new* phase (e.g. from the browser).
    # Read the phase before the staleness check and clear only within it: a turn
    # processed in between must not lose the new phase's orders.
    _refuse_if_phase_moved(str(game_id), req.expected_phase_code, clearing=True)
    game = game_service.load(str(game_id))
    phase = req.expected_phase_code or (game.state.phase_name if game is not None else None)
    _refuse_if_stale(str(game_id), req.client_timestamp)
    try:
        game_service.clear_orders(str(game_id), power, expected_phase_code=phase)
    except StaleGameError as e:
        if req.expected_phase_code is not None:
            raise _phase_moved(str(game_id), req.expected_phase_code, clearing=True) from e
        raise HTTPException(
            status_code=409,
            detail="The turn was processed while your orders were being cleared; none were cleared. "
            "Check the new board and try again.",
        ) from e
    invalidate_cache(f"games/{game_id}")
    return {"status": "ok"}
