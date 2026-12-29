"""Thin repository for games under the new engine.

A game is persisted as ``games.state_json`` (the serialized ``GameState``) plus
``games.pending_orders`` (``{power: [order_str]}`` submitted-but-not-adjudicated).
The denormalised ``current_*``/``phase_code``/``status`` columns are kept in sync so
existing peripheral code (deadline scheduler, channels, listings) keeps working.

Player→power assignments live in the ``players`` table (not engine-coupled) and are
read here for convenience.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlalchemy.orm import object_session

from persistence.database import (
    GameModel,
    GameTurnHistoryModel,
    MapSnapshotModel,
    PlayerModel,
    upsert_map_snapshot,
    turn_history_key,
    upsert_turn_history,
    utcnow_naive,
)

__all__ = ["GameRepo", "PhaseInputsChangedError", "StaleGameError", "WaitFlagRaisedError"]


def _stamp_phase_start(row: GameModel, new_phase_code: str) -> None:
    """Record when a phase began, on the write that changes ``phase_code``.

    Compared against the bot's ``client_timestamp`` on order submission (see
    ``GameModel.phase_started_at``). Stamped whenever the code actually changes,
    and also when the column is still ``NULL`` (a game created before the
    column existed gets a value on its next write of any kind), never on a
    same-phase rewrite such as ``concede`` -- a power leaving mid-phase does
    not make everyone else's in-flight orders stale.
    """
    if row.phase_started_at is None or row.phase_code != new_phase_code:
        row.phase_started_at = utcnow_naive()


def _pending(row: GameModel) -> dict[str, list[str]]:
    return {k: list(v) for k, v in dict(row.pending_orders or {}).items()}


def _draw_votes(row: Any) -> dict[str, str]:
    return {k: str(v) for k, v in dict(row.draw_votes or {}).items()}


def _dummies(row: Any) -> frozenset[str]:
    return frozenset(str(p) for p in row.dummy_powers or ())


def _check_not_completed(row: Any, game_id: str, refuse_completed: bool) -> None:
    if refuse_completed and str(row.status or "").lower() == "completed":
        raise StaleGameError(f"game {game_id} has already ended")


class StaleGameError(RuntimeError):
    """Raised by ``GameRepo.save_state`` when ``expected_phase_code`` no longer
    matches the persisted row: another process advanced the phase after this
    caller loaded its state (concurrent ``process_turn``). Multiple uvicorn workers
    each have their own in-process ``asyncio.Lock``, so that lock alone cannot
    prevent two workers from adjudicating the same phase; this is the cross-process
    guard, checked at the point of writing the result back."""


class PhaseInputsChangedError(StaleGameError):
    """``save_state`` was told which board and ``pending_orders`` the adjudication
    used, and one changed before the write: an order arrived, or a power
    conceded, mid-adjudication. The phase has not moved, so the caller should
    adjudicate again rather than drop the change."""


class DeadlineChangedError(StaleGameError):
    """``save_state(expected_deadline=...)`` found another deadline on the
    locked row: someone set or cleared it after the deadline scheduler saw it
    fall due (EF3). Nothing was written; the turn waits for the new deadline."""


def _naive_utc(value: Optional[datetime]) -> Optional[datetime]:
    """``games.deadline`` is naive UTC; compare like with like."""
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


class WaitFlagRaisedError(StaleGameError):
    """``save_state(refuse_if_waiting=True)`` found a wait flag up on the
    locked row: a player asked the table to wait after the auto-process
    readiness check (DH4). Nothing was written; the turn is not ready after
    all, and waits for the flag to be lowered or for the deadline."""


def _turns_before(history: Optional[dict[str, Any]], turn: int) -> dict[str, Any]:
    """The entries of a ``{turn_number_str: ...}`` history for turns before
    ``turn`` (a key that is not a turn number, only possible in a hand-edited
    import, is dropped with the rewound turns)."""
    return {k: v for k, v in (history or {}).items() if str(k).isdigit() and int(k) < turn}


def _replace_turn_history(session: Any, row: GameModel) -> None:
    """Rebuild a game's ``game_turn_history`` rows from its JSON history
    columns, in the caller's transaction (an import overwrites them wholesale).
    Each row's phase comes from the turn's ``map_snapshots`` row, now or when
    it is written (``upsert_map_snapshot``); a key that is not a canonical turn
    number (``turn_history_key``, only in a hand-edited import) gets no row."""
    session.query(GameTurnHistoryModel).filter(GameTurnHistoryModel.game_id == row.id).delete(
        synchronize_session=False
    )
    orders = {n: v for k, v in dict(row.order_history or {}).items() if (n := turn_history_key(k)) is not None}
    resolutions = {
        n: v for k, v in dict(row.resolution_history or {}).items() if (n := turn_history_key(k)) is not None
    }
    phases = dict(
        session.query(MapSnapshotModel.turn_number, MapSnapshotModel.phase_code)
        .filter(MapSnapshotModel.game_id == row.id)
        .all()
    )
    for turn in sorted(set(orders) | set(resolutions)):
        upsert_turn_history(
            session,
            game_id=int(row.id),
            turn_number=turn,
            phase_code=phases.get(turn),
            orders=orders.get(turn),
            resolution=resolutions.get(turn),
        )


def _write_state(
    row: GameModel,
    state_json: dict[str, Any],
    *,
    phase_code: str,
    status: str,
    last_resolution: Optional[dict[str, Any]] = None,
    order_history_entry: Optional[dict[str, list[str]]] = None,
    resolution_history_entry: Optional[dict[str, Any]] = None,
    turn_processed: bool = True,
) -> None:
    """``save_state``'s write, on a row the caller has locked and checked: the
    next board, its phase and status, the counters, and the per-phase columns
    cleared (a phase transition, or the game ending, ends them all). The
    deadline and its reminder are per-phase too: spent here, under the same
    lock as the phase change, or the deadline scheduler could read the new
    phase with the old phase's deadline past due and process it (DH3). The
    caller arms the new phase's deadline, if it gets one.

    ``turn_processed=False`` (a game ended by a draw, a concession or a seat
    made a dummy -- ``end_game_if``) leaves ``current_turn`` alone: no turn was
    adjudicated, so no history entry or ``map_snapshots`` row exists for a next
    number, and game lists would show a turn ``/history/{n}`` cannot find."""
    row.pending_orders = {}
    row.draw_votes = {}
    row.wait_flags = {}
    row.deadline = None
    row.reminded_deadline = None
    row.state_json = state_json
    adjudicated_phase = row.phase_code
    _stamp_phase_start(row, phase_code)
    row.phase_code = phase_code
    row.status = status
    if last_resolution is not None:
        row.last_resolution = last_resolution
    turn_key = str(int(row.current_turn or 0))
    if order_history_entry:
        history = dict(row.order_history or {})
        history[turn_key] = order_history_entry
        row.order_history = history
    if resolution_history_entry is not None:
        # Keyed by the turn being *left behind*, exactly like
        # ``order_history`` -- so ``order_history[t]`` and
        # ``resolution_history[t]`` are the orders and their outcomes for
        # the same turn. ``last_resolution`` still holds the newest one;
        # this is the one that survives the next turn.
        resolutions = dict(row.resolution_history or {})
        resolutions[turn_key] = resolution_history_entry
        row.resolution_history = resolutions
    if order_history_entry or resolution_history_entry is not None:
        # EU-M2: the same entries as one ``game_turn_history`` row, in this
        # transaction (the table is what is read; the JSON columns are still written).
        upsert_turn_history(
            object_session(row),
            game_id=int(row.id),
            turn_number=int(turn_key),
            phase_code=adjudicated_phase,
            orders=order_history_entry or None,
            resolution=resolution_history_entry,
        )
    if turn_processed:
        row.current_turn = int(row.current_turn or 0) + 1
    row.current_year = state_json.get("year", row.current_year)
    row.updated_at = utcnow_naive()


class GameRepo:
    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    # -- lookups ----------------------------------------------------------

    def _row(self, session: Any, game_id: str, *, lock: bool = False) -> Optional[GameModel]:
        """The game's row. ``lock=True`` takes it ``FOR UPDATE`` for the rest of
        the transaction: a check-then-write on ``phase_code`` is only a guard if
        no other transaction can change the row between the check and the write
        -- a plain read let two workers both pass the check and both write."""
        query = session.query(GameModel)
        if lock:
            query = query.with_for_update()
        row = query.filter_by(game_id=str(game_id)).first()
        if row is None:
            try:
                row = query.filter_by(id=int(game_id)).first()
            except (ValueError, TypeError):
                row = None
        return row

    def exists(self, game_id: str) -> bool:
        with self._session_factory() as session:
            return self._row(session, game_id) is not None

    def get_state_json(self, game_id: str) -> Optional[dict[str, Any]]:
        with self._session_factory() as session:
            row = self._row(session, game_id)
            return dict(row.state_json) if row is not None and row.state_json else None

    def get_pending_orders(self, game_id: str) -> dict[str, list[str]]:
        with self._session_factory() as session:
            row = self._row(session, game_id)
            return {} if row is None else _pending(row)

    def modify_pending_orders(
        self,
        game_id: str,
        change: Callable[[dict[str, list[str]]], dict[str, list[str]]],
        *,
        expected_phase_code: Optional[str] = None,
    ) -> dict[str, list[str]]:
        """Replace ``pending_orders`` with ``change(current)``, atomically.

        One locked read-modify-write. A read in one transaction and a write in
        another lost whichever of two concurrent
        submissions wrote first -- two players ordering at the same moment, and
        one's orders were gone. ``expected_phase_code`` refuses (``StaleGameError``)
        orders validated against a phase that has since been processed, which
        would otherwise land in the next one. Returns the new value.
        """
        with self._session_factory() as session:
            row = self._locked_row(session, game_id, expected_phase_code)
            updated = change(_pending(row))
            row.pending_orders = updated
            session.commit()
            return updated

    def modify_draw_votes(
        self,
        game_id: str,
        change: Callable[[dict[str, str]], dict[str, str]],
        *,
        expected_phase_code: Optional[str] = None,
        refuse_completed: bool = False,
    ) -> dict[str, str]:
        """``draw_votes`` = ``change(current)`` in one locked transaction (see
        ``modify_pending_orders``: two votes cast together lost one).

        ``refuse_completed`` refuses (``StaleGameError``) a row whose game has
        already ended. A draw keeps the phase code, so ``expected_phase_code``
        alone let a vote that loaded the board before a concurrent draw committed
        be recorded on the finished game."""
        with self._session_factory() as session:
            row = self._locked_row(session, game_id, expected_phase_code)
            _check_not_completed(row, game_id, refuse_completed)
            updated = change(_draw_votes(row))
            row.draw_votes = updated
            session.commit()
            return updated

    def _locked_row(self, session: Any, game_id: str, expected_phase_code: Optional[str]) -> GameModel:
        row = self._row(session, game_id, lock=True)
        if row is None:
            raise ValueError(f"game {game_id} not found")
        if expected_phase_code is not None and row.phase_code != expected_phase_code:
            raise StaleGameError(
                f"game {game_id} has moved on from {expected_phase_code} to {row.phase_code}"
            )
        return row

    def get_draw_votes(self, game_id: str) -> dict[str, str]:
        """Current phase's ``{power: "yes"}`` draw votes (empty if none cast)."""
        with self._session_factory() as session:
            row = self._row(session, game_id)
            return {} if row is None else _draw_votes(row)

    def get_last_resolution(self, game_id: str) -> Optional[dict[str, Any]]:
        """The most recent adjudication result, or ``None`` if the game has not yet
        processed a turn."""
        with self._session_factory() as session:
            row = self._row(session, game_id)
            if row is None or not row.last_resolution:
                return None
            return dict(row.last_resolution)

    def _turn_history(self, game_id: str, part: str) -> dict[str, dict[str, Any]]:
        """One part (``orders`` or ``resolution``) of the game's
        ``game_turn_history`` rows as ``{turn_number_str: value}``, in turn
        order; a row without that part is left out. The game is found as
        ``_row`` finds it (its ``game_id``, else its numeric ``id``) without
        loading the row, then the history is one query."""
        column = getattr(GameTurnHistoryModel, part)
        with self._session_factory() as session:
            pk = session.query(GameModel.id).filter(GameModel.game_id == str(game_id)).scalar()
            if pk is None:
                try:
                    pk = session.query(GameModel.id).filter(GameModel.id == int(game_id)).scalar()
                except (ValueError, TypeError):
                    pk = None
            if pk is None:
                return {}
            rows = (
                session.query(GameTurnHistoryModel.turn_number, column)
                .filter(GameTurnHistoryModel.game_id == pk)
                .order_by(GameTurnHistoryModel.turn_number)
                .all()
            )
            return {str(turn): dict(value) for turn, value in rows if value is not None}

    def get_order_history(self, game_id: str) -> dict[str, dict[str, list[str]]]:
        """Per-turn submitted-order history ``{turn: {power: [order_str]}}`` (empty
        before the first processed turn), from ``game_turn_history``."""
        return self._turn_history(game_id, "orders")

    def get_resolution_history(self, game_id: str) -> dict[str, dict[str, Any]]:
        """Per-turn adjudication results ``{turn: resolution_dict}`` (empty before
        the first processed turn), from ``game_turn_history``."""
        return self._turn_history(game_id, "resolution")

    def get_meta(self, game_id: str) -> Optional[dict[str, Any]]:
        with self._session_factory() as session:
            row = self._row(session, game_id)
            if row is None:
                return None
            return {
                "game_id": row.game_id,
                "map_name": row.map_name,
                "phase_code": row.phase_code,
                "status": row.status,
                "deadline": row.deadline,
                "phase_length_seconds": row.phase_length_seconds,
                "deadline_schedule": row.deadline_schedule,
                "phase_started_at": row.phase_started_at,
                "current_turn": int(row.current_turn or 0),
                "dummy_powers": sorted(row.dummy_powers or []),
                "created_by_user_id": row.created_by_user_id,
                "auto_process": bool(row.auto_process),
                "wait_flags": sorted(p for p, on in (row.wait_flags or {}).items() if on),
                # W8: whether joining needs a password -- never the hash itself.
                "private": row.join_password_hash is not None,
                "anonymous": bool(row.anonymous),
                "random_powers": bool(row.random_powers),
                "daide": bool(row.daide),
            }

    def players(self, game_id: str) -> dict[str, dict[str, Any]]:
        """power -> {user_id, is_active} from the players table."""
        with self._session_factory() as session:
            row = self._row(session, game_id)
            if row is None:
                return {}
            out: dict[str, dict[str, Any]] = {}
            for p in session.query(PlayerModel).filter_by(game_id=row.id).all():
                out[p.power_name] = {
                    "user_id": p.user_id,
                    "is_active": getattr(p, "is_active", True),
                }
            return out

    # -- writes -----------------------------------------------------------

    def create(
        self,
        map_name: str,
        state_json: dict[str, Any],
        phase_code: str,
        game_id: Optional[str] = None,
        phase_length_seconds: Optional[int] = None,
        created_by_user_id: Optional[int] = None,
        dummy_powers: Optional[list[str]] = None,
        auto_process: bool = False,
        join_password_hash: Optional[str] = None,
        deadline_schedule: Optional[dict[str, Any]] = None,
        anonymous: bool = False,
        random_powers: bool = False,
        daide: bool = False,
        opening_board: Optional[dict[str, Any]] = None,
    ) -> str:
        """Insert a new game row and return its ``game_id`` string.

        When ``game_id`` is not given it defaults to the integer primary key (as a
        string), keeping ids stable and numeric for callers.

        ``opening_board``, when given, is the view-shaped ``units`` and
        ``supply_centers`` of ``state_json``: they are recorded, in the same
        transaction, as the game's turn-0 ``map_snapshots`` row (the board turn 0
        is played on), so ``/history/0`` reads like every later turn.
        """
        with self._session_factory() as session:
            row = GameModel(
                game_id=str(game_id) if game_id is not None else "",
                map_name=map_name,
                state_json=state_json,
                pending_orders={},
                draw_votes={},
                phase_code=phase_code,
                status="active",
                current_turn=0,
                current_year=state_json.get("year", 1901),
                phase_started_at=utcnow_naive(),
                phase_length_seconds=phase_length_seconds,
                created_by_user_id=created_by_user_id,
                dummy_powers=sorted(dummy_powers or []),
                auto_process=auto_process,
                wait_flags={},
                join_password_hash=join_password_hash,
                deadline_schedule=deadline_schedule,
                anonymous=anonymous,
                random_powers=random_powers,
                daide=daide,
            )
            session.add(row)
            session.flush()  # assign the integer PK
            if game_id is None:
                row.game_id = str(row.id)
            if opening_board is not None:
                session.add(MapSnapshotModel(
                    game_id=row.id,
                    turn_number=0,
                    phase_code=phase_code,
                    units=opening_board["units"],
                    supply_centers=opening_board["supply_centers"],
                    state_json=state_json,
                ))
            session.commit()
            return row.game_id

    def save_state(
        self,
        game_id: str,
        state_json: dict[str, Any],
        *,
        phase_code: str,
        status: str,
        expected_phase_code: Optional[str] = None,
        expected_pending_orders: Optional[dict[str, list[str]]] = None,
        expected_state_json: Optional[dict[str, Any]] = None,
        expected_dummy_powers: Optional[frozenset[str]] = None,
        last_resolution: Optional[dict[str, Any]] = None,
        order_history_entry: Optional[dict[str, list[str]]] = None,
        resolution_history_entry: Optional[dict[str, Any]] = None,
        refuse_completed: bool = False,
        refuse_if_waiting: bool = False,
        wait_flags_ignored: frozenset[str] = frozenset(),
        board: Optional[dict[str, Any]] = None,
        expected_deadline: Optional[datetime] = None,
    ) -> bool:
        """Persist the next ``GameState`` and bump the phase counter. When given, the
        adjudication ``last_resolution`` is stored for later resolution-map rendering,
        and ``order_history_entry`` (the just-adjudicated ``{power: [order_str]}``) is
        appended to ``order_history`` under the turn number being left behind.

        ``expected_phase_code``, when given, must match the row's current
        ``phase_code`` or a ``StaleGameError`` is raised instead of writing --
        the optimistic-concurrency check that keeps two concurrent
        ``process_turn`` calls (e.g. from two uvicorn workers) from both adjudicating
        the same phase and one silently clobbering the other's result. The row is
        locked for the check, so a concurrent writer waits and then sees the new
        phase instead of the one it loaded.

        ``expected_pending_orders``, ``expected_state_json`` and
        ``expected_dummy_powers``, when given, must equal what is stored or
        ``PhaseInputsChangedError`` is raised: an order accepted (or a concession
        written, a seat made a dummy) after the caller read them would otherwise be cleared,
        overwritten unadjudicated, or left out of the turn's ending (CB1).

        A phase transition ends everything scoped to the old phase, so
        ``pending_orders``, ``draw_votes`` and ``wait_flags`` are cleared in this same
        transaction -- clearing them in a later one wiped orders already
        submitted for the *new* phase in between. So are ``deadline`` and
        ``reminded_deadline`` (DH3); returns whether a deadline was spent, for
        the turn notice's "No deadline is set for ..." (BE1).

        ``refuse_completed`` refuses (``StaleGameError``) to write over a game that has
        already ended: two deciding draw votes cast together both reach quorum,
        and the phase code (which a draw keeps) cannot tell the second one that the
        first already ended the game.

        ``refuse_if_waiting`` refuses (``WaitFlagRaisedError``) while any wait
        flag is up, checked on the locked row: only auto-processing honours wait
        flags, and a flag raised after its readiness check must still hold the
        turn (DH4). A deadline and the manual process leave it off. A flag
        held by a power in ``wait_flags_ignored`` -- one that has left the game
        on the board this write replaces (DO1) -- does not count.

        ``board``, the view-shaped ``units`` and ``supply_centers`` of
        ``state_json``, is recorded in the same transaction as the
        ``map_snapshots`` row of the turn number this write produces (the board
        that turn begins on). Written later, in a transaction of its own and
        under a re-read ``current_turn``, a restore landing in between gave a
        turn a second row (DE4).

        ``expected_deadline``, when given, must equal the row's ``deadline`` or
        ``DeadlineChangedError`` is raised: the deadline scheduler passes the
        deadline it saw fall due, so an extension (or a clear) committed after
        its due check holds the turn instead of being wiped with the phase
        (EF3). ``POST /games/{id}/deadline`` writes the same row, so the lock
        taken here orders the two."""
        guarded = (
            refuse_completed
            or expected_phase_code is not None
            or expected_pending_orders is not None
            or expected_state_json is not None
            or expected_dummy_powers is not None
            or refuse_if_waiting
            or expected_deadline is not None
        )
        with self._session_factory() as session:
            row = self._row(session, game_id, lock=guarded)
            if row is None:
                raise ValueError(f"game {game_id} not found")
            _check_not_completed(row, game_id, refuse_completed)
            if expected_phase_code is not None and row.phase_code != expected_phase_code:
                raise StaleGameError(
                    f"game {game_id}: expected phase {expected_phase_code!r} but the "
                    f"persisted phase is {row.phase_code!r} -- already processed "
                    "concurrently"
                )
            if (expected_pending_orders is not None and _pending(row) != expected_pending_orders) or (
                expected_state_json is not None and row.state_json != expected_state_json
            ):
                raise PhaseInputsChangedError(
                    f"game {game_id}: orders or the board changed while the turn was being adjudicated"
                )
            if expected_dummy_powers is not None and _dummies(row) != expected_dummy_powers:
                raise PhaseInputsChangedError(
                    f"game {game_id}: the civil-disorder powers changed while the turn was being adjudicated"
                )
            if expected_deadline is not None and _naive_utc(row.deadline) != _naive_utc(expected_deadline):
                raise DeadlineChangedError(
                    f"game {game_id}: the deadline changed after it fell due "
                    f"(expected {expected_deadline!r}, stored {row.deadline!r})"
                )
            if refuse_if_waiting and any(on and p not in wait_flags_ignored for p, on in (row.wait_flags or {}).items()):
                raise WaitFlagRaisedError(f"game {game_id}: a wait flag was raised while the turn was being adjudicated")
            spent_deadline = row.deadline is not None
            _write_state(
                row,
                state_json,
                phase_code=phase_code,
                status=status,
                last_resolution=last_resolution,
                order_history_entry=order_history_entry,
                resolution_history_entry=resolution_history_entry,
            )
            if board is not None:
                upsert_map_snapshot(
                    session,
                    game_id=int(row.id),
                    turn_number=int(row.current_turn),
                    phase_code=phase_code,
                    units=board["units"],
                    supply_centers=board["supply_centers"],
                    state_json=state_json,
                )
            session.commit()
            return spent_deadline

    def end_game_if(
        self,
        game_id: str,
        decide: Callable[[dict[str, Any], dict[str, str], frozenset[str]], Optional[tuple[dict[str, Any], str, str]]],
        *,
        expected_phase_code: Optional[str] = None,
        refuse_completed: bool = False,
    ) -> bool:
        """End the game if ``decide(state_json, draw_votes, dummy_powers)`` says
        so, deciding and writing in one transaction on the row taken ``FOR
        UPDATE`` (CB1). ``decide`` returns ``(state_json, phase_code, status)``
        to write, as ``save_state`` would, or ``None`` to leave the game as it
        is. Returns whether it wrote.

        A game ends this way when a write that is not a turn completes an ending
        -- a yes vote, a concession, a seat made a dummy (BZ1, BZ4) -- and each
        such write calls this after committing its own change. Every input is
        read on the locked row, so of two such writes racing, the one deciding
        second sees both; decided on separate unlocked reads, each could miss
        the other's write and both leave the game running.

        ``expected_phase_code`` and ``refuse_completed`` refuse
        (``StaleGameError``) as in ``save_state``."""
        with self._session_factory() as session:
            row = self._locked_row(session, game_id, expected_phase_code)
            _check_not_completed(row, game_id, refuse_completed)
            decided = decide(dict(row.state_json or {}), _draw_votes(row), _dummies(row))
            if decided is None:
                return False
            state_json, phase_code, status = decided
            _write_state(row, state_json, phase_code=phase_code, status=status, turn_processed=False)
            session.commit()
            return True

    def restore_state(
        self,
        game_id: str,
        state_json: dict[str, Any],
        *,
        phase_code: str,
        turn: Optional[int] = None,
    ) -> None:
        """Overwrite the live ``state_json``/``phase_code`` from a snapshot.

        An explicit, caller-decided rollback -- unlike ``save_state`` there is no
        staleness check; the caller has already chosen to discard whatever is
        currently live (the row is still taken ``FOR UPDATE``, so a turn being
        processed concurrently either commits first and is rewound, or waits and
        then fails its own phase check). Also clears ``pending_orders``,
        ``draw_votes``, ``wait_flags`` and ``deadline`` with its
        ``reminded_deadline`` (all belong to whatever phase was live before the
        restore, not the restored one: a deadline armed for a later phase would
        otherwise fire on the restored phase; the caller arms the restored
        phase's own, as after a processed turn) and takes ``status`` from the
        state itself, so a finished game restored or imported is still listed as
        finished.

        ``turn``, the restored snapshot's ``map_snapshots.turn_number`` (the
        board turn ``turn`` began on), rewinds the turn record with the board:
        ``current_turn`` becomes ``turn``; ``order_history`` and
        ``resolution_history`` lose every key ``>= turn`` (turn ``turn``'s orders
        were adjudicated from this board and are about to be replayed);
        ``last_resolution`` becomes ``resolution_history[turn - 1]``, the turn
        that produced this board, or null; and the ``map_snapshots`` rows of
        turns after ``turn`` are deleted, since those boards were never reached
        from the restored one and the replayed turns write their own rows under
        the same numbers. ``None`` (a test or tool setting up a board, not a
        rollback) leaves the turn record alone.
        """
        with self._session_factory() as session:
            row = self._row(session, game_id, lock=True)
            if row is None:
                raise ValueError(f"game {game_id} not found")
            row.state_json = state_json
            _stamp_phase_start(row, phase_code)
            row.phase_code = phase_code
            row.status = str(state_json.get("status", "ACTIVE")).lower()
            row.pending_orders = {}
            row.draw_votes = {}
            row.wait_flags = {}
            row.deadline = None
            row.reminded_deadline = None
            if turn is not None:
                turn = int(turn)
                row.current_turn = turn
                row.order_history = _turns_before(row.order_history, turn)
                row.resolution_history = _turns_before(row.resolution_history, turn)
                row.last_resolution = (
                    session.query(GameTurnHistoryModel.resolution)
                    .filter(GameTurnHistoryModel.game_id == row.id, GameTurnHistoryModel.turn_number == turn - 1)
                    .scalar()
                )
                session.query(GameTurnHistoryModel).filter(
                    GameTurnHistoryModel.game_id == row.id, GameTurnHistoryModel.turn_number >= turn
                ).delete(synchronize_session=False)
                session.query(MapSnapshotModel).filter(
                    MapSnapshotModel.game_id == row.id, MapSnapshotModel.turn_number > turn
                ).delete(synchronize_session=False)
            row.updated_at = utcnow_naive()
            session.commit()

    def set_histories(
        self,
        game_id: str,
        *,
        order_history: Optional[dict[str, Any]] = None,
        resolution_history: Optional[dict[str, Any]] = None,
        current_turn: Optional[int] = None,
        last_resolution: Optional[dict[str, Any]] = None,
    ) -> None:
        """Overwrite the per-turn histories wholesale, for importing a saved game.

        Not part of normal play -- ``save_state`` appends one turn at a time.
        ``current_turn`` is restored alongside them so the next processed turn
        keys its history entry correctly rather than overwriting turn 0, and
        ``last_resolution`` so "what happened last turn" still has an answer.
        """
        with self._session_factory() as session:
            row = self._row(session, game_id)
            if row is None:
                raise ValueError(f"game {game_id} not found")
            if order_history is not None:
                row.order_history = dict(order_history)
            if resolution_history is not None:
                row.resolution_history = dict(resolution_history)
            if order_history is not None or resolution_history is not None:
                _replace_turn_history(session, row)
            if current_turn is not None:
                row.current_turn = int(current_turn)
            if last_resolution is not None:
                row.last_resolution = dict(last_resolution)
            session.commit()

    def get_join_password_hash(self, game_id: str) -> Optional[str]:
        """W8: the bcrypt hash, for verifying a join. Deliberately not in ``get_meta``."""
        with self._session_factory() as session:
            row = self._row(session, game_id)
            return None if row is None else row.join_password_hash

    def set_join_password_hash(self, game_id: str, password_hash: Optional[str]) -> None:
        with self._session_factory() as session:
            row = self._row(session, game_id)
            if row is None:
                raise ValueError(f"game {game_id} not found")
            row.join_password_hash = password_hash
            session.commit()

    def set_auto_process(self, game_id: str, enabled: bool) -> None:
        with self._session_factory() as session:
            row = self._row(session, game_id)
            if row is None:
                raise ValueError(f"game {game_id} not found")
            row.auto_process = enabled
            session.commit()

    def modify_wait_flags(
        self,
        game_id: str,
        change: Callable[[set[str]], set[str]],
        *,
        expected_phase_code: Optional[str] = None,
    ) -> list[str]:
        """``wait_flags`` = ``change(current)`` in one locked transaction, refused
        (``StaleGameError``) once ``expected_phase_code`` is no longer live. Two
        flags raised together lost one -- and the turn could then auto-process
        past a player who had asked it to wait. Returns the powers now waiting."""
        with self._session_factory() as session:
            row = self._locked_row(session, game_id, expected_phase_code)
            current = {p for p, on in (row.wait_flags or {}).items() if on}
            updated = sorted(change(current))
            row.wait_flags = {p: True for p in updated}
            session.commit()
            return updated

    def modify_daide_passcodes(
        self, game_id: str, change: Callable[[dict[str, str]], dict[str, str]]
    ) -> dict[str, str]:
        """``daide_passcodes`` = ``change(current)`` in one locked transaction (see
        ``modify_pending_orders``: two DAIDE clients seated at once lost one's
        verifier). Returns the new value."""
        with self._session_factory() as session:
            row = self._locked_row(session, game_id, None)
            updated = change(dict(row.daide_passcodes or {}))
            row.daide_passcodes = updated
            session.commit()
            return updated

    def latest_daide_game(self) -> Optional[tuple[str, str, dict[str, str]]]:
        """The newest game marked ``daide`` (highest id) as ``(game_id, status,
        daide_passcodes)``, or ``None`` if there is none."""
        with self._session_factory() as session:
            row = session.query(GameModel).filter(GameModel.daide.is_(True)).order_by(GameModel.id.desc()).first()
            if row is None:
                return None
            return str(row.game_id), str(row.status), dict(row.daide_passcodes or {})

    def modify_dummy_powers(
        self,
        game_id: str,
        change: Callable[[frozenset[str], dict[str, Optional[int]]], list[str]],
        *,
        refuse_completed: bool = False,
    ) -> list[str]:
        """``dummy_powers`` = ``change(current, holders)`` in one locked
        transaction (see ``modify_pending_orders``: two seats made dummies at
        once lost one, CB1). ``holders`` is ``{power: user_id}`` for every seat
        row, read after the game row is locked: a join takes the same lock
        (``DatabaseService.create_player``/``claim_vacant_seat`` with
        ``refuse_dummy``), so a seat cannot be taken between ``change``'s check
        that it is empty and this write (CC3).
        ``refuse_completed`` refuses (``StaleGameError``) a game that has ended.
        Returns the new set, sorted."""
        with self._session_factory() as session:
            row = self._locked_row(session, game_id, None)
            _check_not_completed(row, game_id, refuse_completed)
            holders: dict[str, Optional[int]] = {
                str(p.power_name): p.user_id
                for p in session.query(PlayerModel).filter_by(game_id=row.id).all()
            }
            updated = sorted(change(_dummies(row), holders))
            row.dummy_powers = updated
            session.commit()
            return updated

    def modify_state_json(
        self,
        game_id: str,
        change: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        expected_phase_code: Optional[str] = None,
        refuse_completed: bool = False,
    ) -> dict[str, Any]:
        """``state_json`` = ``change(current)`` in one locked transaction, without
        the turn-counter bump or ``pending_orders`` clearing ``save_state`` does.
        Returns the new value.

        For out-of-band board changes that are not a phase transition --
        currently only ``GameService.concede`` (a power leaving mid-phase must
        not disturb the other powers' already-submitted orders for this phase,
        nor advance the turn counter the way a real ``process_turn`` does).
        ``change`` must not move the phase or end the game: ``phase_code`` and
        ``status`` are left as they are.

        The change is applied to the board read from the locked row, not to one
        the caller loaded earlier: two powers conceding together both loaded the
        same board, and the second write put the first power's units and
        centres back (see ``modify_pending_orders``).

        ``expected_phase_code`` refuses (``StaleGameError``) a row whose phase has
        moved on: the caller checked its request against phase X.
        ``refuse_completed`` refuses (``StaleGameError``) a game that has ended: a
        draw does not move the phase, so the phase check alone would let a
        concession made before it write over the result.
        """
        with self._session_factory() as session:
            row = self._locked_row(session, game_id, expected_phase_code)
            _check_not_completed(row, game_id, refuse_completed)
            updated = change(dict(row.state_json or {}))
            row.state_json = updated
            row.updated_at = utcnow_naive()
            session.commit()
            return updated
