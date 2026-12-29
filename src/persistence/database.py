"""
Database schema migration for Diplomacy game engine.

This migration implements the comprehensive database schema defined in data_spec.md
with proper foreign key relationships and data validation constraints.
"""

from sqlalchemy import create_engine, Column, Integer, String, Boolean, DateTime, Text, ForeignKey, UniqueConstraint, Index, text, inspect, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import declarative_base
from sqlalchemy.orm import relationship, sessionmaker
from sqlalchemy import JSON
from sqlalchemy import false as sa_false
from sqlalchemy.exc import SQLAlchemyError
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

Base = declarative_base()


def utcnow_naive() -> datetime:
    """Current UTC time as a **naive** datetime, for the naive ``DateTime`` columns below.

    Replaces ``datetime.utcnow`` (deprecated in 3.12+). Deliberately naive rather than
    tz-aware: every timestamp column here is a plain ``TIMESTAMP``, and Postgres converts
    a tz-aware value to the *connection's session timezone* before storing it naive — so
    handing it an aware value silently shifts the stored time by the session's offset on
    any non-UTC connection. That is exactly the bug `v2.7.23` fixed for ``games.deadline``.
    Readers here already treat naive values as UTC, so produce naive UTC.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


# Server-side default for the naive columns, matching the Alembic schema. Bare
# ``now()`` would store the session timezone's wall time, not UTC.
UTC_NOW = text("timezone('UTC', now())")


class GameModel(Base):
    """Games table"""
    __tablename__ = 'games'
    
    id = Column(Integer, primary_key=True)
    game_id = Column(String(50), unique=True, nullable=False)
    map_name = Column(String(50), nullable=False, default='standard')
    current_turn = Column(Integer, nullable=False, default=0)
    current_year = Column(Integer, nullable=False, default=1901)
    phase_code = Column(String(10), nullable=False, default='S1901M')
    status = Column(String(20), nullable=False, default='active')
    # New engine (M6): the whole GameState serialized via engine.serialization, plus the
    # submitted-but-not-yet-adjudicated orders keyed by power ({power: [order_str]}).
    # These supersede the legacy relational units/orders/supply_centers storage.
    state_json = Column(JSON, nullable=True)
    pending_orders = Column(JSON, nullable=True)
    # Per-phase draw-vote yes-votes, {power: "yes"} -- absence means no/not-voted.
    # Cleared whenever a turn is processed (same phase-scoped lifetime as
    # pending_orders): a vote is "did this power vote yes to draw this phase",
    # not a standing position.
    draw_votes = Column(JSON, nullable=True)
    # Powers played by civil disorder (W9): a JSON list of power names. Nobody
    # may join them, nobody waits on their orders, and they are left out of
    # draw-vote quorum and deadline-proposal majorities. Null/[] = none.
    dummy_powers = Column(JSON, nullable=True)
    # Who created the game (W9/W8); null for waiting-list and older games.
    created_by_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    # W10: process the turn as soon as every power with something to order has
    # submitted and nobody has a wait flag up. Null/false = manual or deadline.
    auto_process = Column(Boolean, nullable=True)
    # W10: {power: true} -- "don't process yet". Cleared whenever a turn is processed.
    wait_flags = Column(JSON, nullable=True)
    # W8: bcrypt hash of the join password; null = open game. Never serialized.
    join_password_hash = Column(String(100), nullable=True)
    # Chosen at creation and fixed for the game's life. True: players are known
    # only by their power -- every announcement and relayed message names the
    # power alone, and the API hides who holds which seat. False (public): the
    # player's nickname rides along with their power.
    anonymous = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Chosen at creation and fixed for the game's life. True: a joining player
    # does not pick a power -- the server seats them in a random open one.
    random_powers = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Created by the DAIDE listener: its seats are live DAIDE connections held
    # in memory, not players rows, so the full-table rule exempts it.
    daide = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # The DAIDE listener's game only: {power: hex HMAC-SHA256 of its passcode}
    # for every power a DAIDE client holds, so `IAM` reclaims it after an API
    # restart (EK3). Verifiers, never the passcodes; null for any other game.
    daide_passcodes = Column(JSON, nullable=True)
    # The most recent adjudication result (engine.serialization.resolution_to_dict),
    # kept only for rendering the resolution map after a turn is processed.
    last_resolution = Column(JSON, nullable=True)
    # Per-turn history of the orders players submitted, {turn: {power: [order_str]}},
    # appended each process_turn. Powers the /orders/history endpoint (state itself is
    # a single snapshot and does not retain past orders).
    order_history = Column(JSON, nullable=True)
    # ``{turn_number_str: resolution_to_dict(...)}``, appended alongside
    # ``order_history`` on every processed turn. ``last_resolution`` holds only
    # the newest one and is overwritten each turn, so before this column existed
    # "what happened in turn 3" was unanswerable once turn 4 had run -- the
    # orders survived (``order_history``) but their outcomes did not.
    resolution_history = Column(JSON, nullable=True)
    deadline = Column(DateTime, nullable=True)  # Optional deadline for turn processing
    # The deadline whose 10-minute reminder has been sent (naive UTC, like
    # ``deadline``). Durable so a restart or a second uvicorn worker does not
    # send it again; ``DatabaseService.claim_deadline_reminder`` sets it with a
    # conditional UPDATE only one caller can win. Every write of ``deadline``
    # clears it, so a new deadline (even an equal value for a new phase) gets
    # its own reminder.
    reminded_deadline = Column(DateTime, nullable=True)
    # When the players were told the game has started (the start DM). Claimed by
    # a conditional UPDATE (``claim_game_start_announcement``), so of two
    # last-seat requests at once exactly one announces. Null until then.
    start_announced_at = Column(DateTime, nullable=True)
    # How long each phase lasts, in seconds, for a caller that wants to arm an
    # automatic deadline explicitly (``POST /games/{id}/deadline`` with
    # ``phase_length_seconds`` and no ``deadline``). Purely a convenience for
    # that one call -- nothing re-arms a deadline automatically after a turn is
    # processed (Track N: deadlines exist only when set explicitly). ``NULL``
    # means "use the 24 h default"; ``0`` is meaningless here since no code path
    # arms one from this value automatically.
    phase_length_seconds = Column(Integer, nullable=True)
    # An in-flight majority vote to change (or clear) the deadline -- see
    # api.shared's deadline-proposal functions. NULL means no proposal is
    # currently pending; only one may be pending at a time. Shape:
    # {"proposed_by": power, "value_hours": float|None, "votes": {power: "yes"|"no"},
    #  "vote_deadline": iso|None, "created_at": iso}.
    pending_deadline_proposal = Column(JSON, nullable=True)
    # A standing weekly schedule ("Mon, Wed, Fri at 16:00"); while set, every
    # phase's deadline is armed to its next slot (``server.deadline_schedule``).
    # Shape: {"timezone": iana, "slots": [{"day": "MON", "time": "16:00"}]}.
    # NULL = no schedule: deadlines exist only when set explicitly.
    deadline_schedule = Column(JSON, nullable=True)
    # The Telegram group this game belongs to (its announcements go there, only
    # its members see and join the game). A group has at most one game: the
    # partial unique index below, and ``DatabaseService.link_game_to_channel``
    # moves the link rather than adding a second.
    channel_id = Column(String(255), nullable=True)
    channel_settings = Column(JSON, nullable=True)  # Channel settings (auto_post_maps, etc.)
    # When the current ``phase_code`` began (naive UTC). Set on creation and every
    # time the phase changes (``GameRepo.save_state`` / ``restore_state``).
    # The bot sends the wall-clock time an order was
    # *composed* (``client_timestamp``) with every order submission, and a
    # submission composed before this instant was written against a board that
    # no longer exists -- the turn was processed while the message sat in the
    # bot's offline queue -- so ``POST /games/set_orders`` refuses it (409) rather
    # than applying last phase's orders to this phase's units. Nullable only for
    # rows created before the column existed; those games skip the check.
    phase_started_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive, server_default=UTC_NOW)
    updated_at = Column(DateTime, default=utcnow_naive, server_default=UTC_NOW, onupdate=utcnow_naive)
    
    # Relationships
    players = relationship("PlayerModel", back_populates="game", cascade="all, delete-orphan")
    map_snapshots = relationship("MapSnapshotModel", back_populates="game", cascade="all, delete-orphan")
    messages = relationship("MessageModel", back_populates="game", cascade="all, delete-orphan")

    __table_args__ = (
        Index("uq_games_channel_id", channel_id, unique=True, postgresql_where=text("channel_id IS NOT NULL")),
    )


class UserModel(Base):
    """Users table (browser + Telegram). At least one of email or telegram_id must be set."""
    __tablename__ = 'users'
    
    id = Column(Integer, primary_key=True)
    email = Column(String(255), unique=True, nullable=True)  # For browser login
    password_hash = Column(String(255), nullable=True)  # For browser login
    telegram_id = Column(String(255), unique=True, nullable=True)  # For Telegram; null until linked from web
    #: Chosen by the player; optional; unique ignoring case (``uq_users_nickname_lower``).
    #: Never a real name: the system stores none (the bot does not send Telegram names).
    nickname = Column(String(24), nullable=True)
    is_active = Column(Boolean, default=True)
    #: Every access and refresh token carries this as its ``tv`` claim; a token whose
    #: claim differs is rejected, so bumping it ends every session (password reset,
    #: "log out everywhere", deactivation). A token with no claim counts as 0.
    token_version = Column(Integer, nullable=False, default=0, server_default=text("0"))
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)
    
    # Relationships
    players = relationship("PlayerModel", back_populates="user")
    messages_sent = relationship("MessageModel", foreign_keys="MessageModel.sender_user_id", back_populates="sender")
    # Note: messages_received removed - recipient_user_id doesn't exist in database schema
    link_codes = relationship("LinkCodeModel", back_populates="user", cascade="all, delete-orphan")

    __table_args__ = (Index("uq_users_nickname_lower", func.lower(nickname), unique=True),)


class LinkCodeModel(Base):
    """One-time codes for linking Telegram to a browser account."""
    __tablename__ = 'link_codes'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    code = Column(String(64), unique=True, nullable=False)  # sha256(code), hex: never the code itself
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=utcnow_naive, server_default=UTC_NOW)
    
    # Relationships
    user = relationship("UserModel", back_populates="link_codes")


class FeedbackModel(Base):
    """What a player reported with ``/feedback`` or the web's feedback page.

    ``game_id`` is the public game id as the player gave it, not a foreign key:
    a report outlives the game it is about. ``phase_code`` is that game's phase
    when the report came in. The maintainer is DMed each one
    (``DIPLOMACY_ADMIN_TELEGRAM_ID``); ``GET /admin/feedback`` lists them.
    """
    __tablename__ = 'feedback'

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    source = Column(String(16), nullable=False)
    game_id = Column(String(50), nullable=True)
    phase_code = Column(String(10), nullable=True)
    text = Column(Text, nullable=False)
    created_at = Column(DateTime, default=utcnow_naive, nullable=False)

    __table_args__ = (Index('ix_feedback_user_created', 'user_id', 'created_at'),)


class WaitingListModel(Base):
    """Players queued for automatic game matching (the Telegram bot's ``/wait``).

    This used to be ``telegram_bot/games.py``'s ``WAITING_LIST`` module global, a
    plain in-memory list (G5). Two consequences made that untenable: the bot is
    restarted on every deploy, so a partially filled queue silently vanished and
    the players in it waited forever for a game that would never be created; and
    it put game state in the bot, which is meant to be a thin client over the
    HTTP API. The queue now lives here, server-side, and the bot posts to
    ``/waiting_list/join``.

    ``telegram_id`` is unique, so a double ``/wait`` is a no-op rather than two
    slots for one person. Ordering is by ``joined_at`` (FIFO), so filling a queue
    consumes exactly the longest-waiting ``WAITING_LIST_SIZE`` entries and an
    8th queued player is held for the next game rather than dropped.
    """
    __tablename__ = 'waiting_list'

    id = Column(Integer, primary_key=True)
    telegram_id = Column(String(255), unique=True, nullable=False)
    joined_at = Column(DateTime, default=utcnow_naive, nullable=False)

    __table_args__ = (
        Index('ix_waiting_list_joined_at', 'joined_at'),
    )


class BotOutboxModel(Base):
    """Server-to-bot notifications waiting to be delivered (the *server-side outbox*).

    The API used to ``requests.post`` every player DM straight at a small HTTP
    server the bot ran on port 8081, with a two-second timeout and the failure
    merely logged. That was fragile even on one host and unacceptable once the
    bot moved to a VPS and reached the API over a WireGuard tunnel to a home
    server (v2.7.68-v2.7.84; one host again since). An outage during a
    deadline meant every "turn processed" DM for that game was
    gone for good.

    Now every notification is *committed here first*, in the same database the
    game state lives in, and the bot **pulls** it: ``GET /bot/outbox`` returns
    undelivered rows in id order, the bot sends each one to Telegram, and
    ``POST /bot/outbox/ack`` marks them delivered. Nothing is deleted until the
    bot says it went out, so an outage of any length only delays delivery. The
    bot renders ``created_at`` into the message when delivery was late, so a
    player can tell a reminder that arrived on time from one that was held up.

    ``kind`` says how the bot delivers a row: ``"dm"`` (a player DM;
    ``telegram_id`` is the user), or ``"channel_text"``, ``"channel_map"`` and
    ``"channel_create_thread"`` (a group post; ``telegram_id`` is the chat id).
    ``payload`` is per-kind JSON: a DM's inline ``buttons``, a channel post's
    ``dm_start`` deep link, or the map image's ``game_id`` and ``path``.
    ``attempts``/``last_error`` record permanent Telegram-side failures
    (user blocked the bot, chat not found) that the bot reports back via the
    ack endpoint; such rows are marked delivered with the error kept, so they
    stop being retried but stay auditable.
    """
    __tablename__ = 'bot_outbox'

    id = Column(Integer, primary_key=True)
    kind = Column(String(32), nullable=False, default='dm')
    telegram_id = Column(String(64), nullable=False)
    message = Column(Text, nullable=False)
    payload = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive, nullable=False)
    delivered_at = Column(DateTime, nullable=True)
    attempts = Column(Integer, default=0, nullable=False)
    last_error = Column(Text, nullable=True)

    __table_args__ = (
        Index('ix_bot_outbox_delivered_at_id', 'delivered_at', 'id'),
    )


class IdempotencyKeyModel(Base):
    """Stored responses for requests the bot may deliver more than once.

    The bot keeps every write it makes on a player's behalf (orders, messages)
    in a durable local queue and retries until the API acknowledges it. A retry
    is only safe if the *first* attempt cannot have been applied invisibly --
    and it can: a request that reached the API but whose response was lost to
    a dropped connection looks, from the bot's side, exactly like one that never
    arrived. Replaying it blind would post the same broadcast twice.

    So the bot stamps each queued write with a UUID ``Idempotency-Key`` header,
    and ``server.api.idempotency.IdempotencyMiddleware`` stores the first
    response under that key and replays it verbatim to any later request
    bearing the same key. The key is reserved (a row with ``status_code`` 0 and no
    ``response_json``) before the route runs, so the primary key admits exactly
    one of two concurrent same-key requests, across workers; the row is filled
    with the reply, or deleted if the request stores none. Only honoured for
    callers presenting the bot secret
    (``X-Bot-Secret``): the key space is otherwise a way for an anonymous
    client to fill this table or to read back a stored response.

    Rows are purged after ``IDEMPOTENCY_RETENTION_DAYS`` by the deadline
    scheduler; a queued request older than that has long since been either
    delivered or reported as failed to the player.
    """
    __tablename__ = 'idempotency_keys'

    key = Column(String(128), primary_key=True)
    endpoint = Column(String(255), nullable=False)
    status_code = Column(Integer, nullable=False)
    response_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive, nullable=False)

    __table_args__ = (
        Index('ix_idempotency_keys_created_at', 'created_at'),
    )


class PasswordResetTokenModel(Base):
    """One-time tokens for password reset (forgot password flow)."""
    __tablename__ = 'password_reset_tokens'

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    token = Column(String(64), unique=True, nullable=False)  # sha256(token), hex: never the token itself
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=utcnow_naive, server_default=UTC_NOW)

    # Relationships
    user = relationship("UserModel", backref="password_reset_tokens")


class PlayerModel(Base):
    """Players/Powers table"""
    __tablename__ = 'players'
    
    id = Column(Integer, primary_key=True)
    game_id = Column(Integer, ForeignKey('games.id', ondelete='CASCADE'), nullable=False)
    power_name = Column(String(20), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id'))
    is_active = Column(Boolean, default=True)
    is_eliminated = Column(Boolean, default=False)
    home_supply_centers = Column(JSON, default=list)
    controlled_supply_centers = Column(JSON, default=list)
    orders_submitted = Column(Boolean, default=False)
    last_order_time = Column(DateTime)
    created_at = Column(DateTime, default=utcnow_naive, server_default=UTC_NOW)
    
    # Constraints and indexes
    __table_args__ = (
        UniqueConstraint('game_id', 'power_name', name='uq_game_power'),
        Index('ix_players_game', 'game_id'),
        # One seat per user per game; a vacant seat (no user) does not count.
        Index(
            'uq_players_game_user', 'game_id', 'user_id', unique=True,
            postgresql_where=text('user_id IS NOT NULL'), sqlite_where=text('user_id IS NOT NULL'),
        ),
    )
    
    # Relationships
    game = relationship("GameModel", back_populates="players")
    user = relationship("UserModel", back_populates="players")


class MapSnapshotModel(Base):
    """Map snapshots table"""
    __tablename__ = 'map_snapshots'
    
    id = Column(Integer, primary_key=True)
    game_id = Column(Integer, ForeignKey('games.id', ondelete='CASCADE'), nullable=False)
    turn_number = Column(Integer, nullable=False)
    phase_code = Column(String(10), nullable=False)
    units = Column(JSON, nullable=False)
    supply_centers = Column(JSON, nullable=False)
    map_image_path = Column(String(255))
    created_at = Column(DateTime, default=utcnow_naive, server_default=UTC_NOW)
    # The full serialized GameState (engine.serialization.state_to_dict) captured at
    # snapshot time, so /restore can rebuild an engine Game via state_from_dict.
    # Purely additive: nullable, so snapshots created before this column existed
    # (which only carry the view-shaped units/supply_centers above) keep working for
    # /history and /replay, they just can't be restored (see restore_game_snapshot).
    state_json = Column(JSON, nullable=True)

    # One row per turn: the board that turn began on. Writers go through
    # ``upsert_map_snapshot``, so a second write of a turn replaces the first.
    __table_args__ = (UniqueConstraint('game_id', 'turn_number', name='uq_map_snapshots_game_turn'),)

    # Relationships
    game = relationship("GameModel", back_populates="map_snapshots")


def upsert_map_snapshot(
    session: Any,
    *,
    game_id: int,
    turn_number: int,
    phase_code: str,
    units: Any,
    supply_centers: Any,
    state_json: Optional[Dict[str, Any]],
    replace: bool = True,
) -> int:
    """Write turn ``turn_number``'s ``map_snapshots`` row in the caller's
    transaction and return its id. A row already there for the turn gets this
    board when ``replace`` (keeping its id, ``created_at`` and
    ``map_image_path``, which only tells the cleanup job what file to delete),
    and is left exactly as it is otherwise."""
    board = {
        "phase_code": phase_code,
        "units": units,
        "supply_centers": supply_centers,
        "state_json": state_json,
    }
    new_row = pg_insert(MapSnapshotModel).values(game_id=game_id, turn_number=turn_number, **board)
    if replace:
        stmt = new_row.on_conflict_do_update(constraint="uq_map_snapshots_game_turn", set_=board)
    else:
        stmt = new_row.on_conflict_do_nothing(constraint="uq_map_snapshots_game_turn")
    written = session.execute(stmt.returning(MapSnapshotModel.id)).scalar_one_or_none()
    # A history row written before its turn's board (a saved-game import
    # writes the histories, then the snapshots) learns its phase here.
    session.query(GameTurnHistoryModel).filter(
        GameTurnHistoryModel.game_id == game_id,
        GameTurnHistoryModel.turn_number == turn_number,
        GameTurnHistoryModel.phase_code.is_(None),
    ).update({"phase_code": phase_code}, synchronize_session=False)
    if written is not None:
        return int(written)
    return int(
        session.query(MapSnapshotModel.id).filter_by(game_id=game_id, turn_number=turn_number).scalar()
    )



class GameTurnHistoryModel(Base):
    """One row per processed turn: the orders adjudicated in it and their outcome.

    The per-turn successor of ``games.order_history`` / ``games.resolution_history``
    (EU-M2): those columns rewrite an ever-growing JSON blob on every save, one
    row here is written once. During the migration both are written in the same
    transaction (``upsert_turn_history``) and every read comes from this table, so
    ``orders`` equals ``order_history[str(turn_number)]`` and ``resolution``
    equals ``resolution_history[str(turn_number)]`` (null where the column has
    no key: a turn nobody ordered in has a resolution but no orders)."""
    __tablename__ = 'game_turn_history'

    id = Column(Integer, primary_key=True)
    game_id = Column(Integer, ForeignKey('games.id', ondelete='CASCADE'), nullable=False)
    # The history key: ``games.current_turn`` when the turn was adjudicated.
    turn_number = Column(Integer, nullable=False)
    # The phase adjudicated in that turn (``S1901M``); null when unknown (an
    # imported history, or a backfilled turn with no ``map_snapshots`` row).
    phase_code = Column(String(10), nullable=True)
    orders = Column(JSON, nullable=True)  # {power: [order_str]}
    resolution = Column(JSON, nullable=True)  # engine.serialization.resolution_to_dict
    created_at = Column(DateTime, nullable=False, default=utcnow_naive, server_default=UTC_NOW)

    __table_args__ = (UniqueConstraint('game_id', 'turn_number', name='uq_game_turn_history_game_turn'),)


# A history key that becomes a ``game_turn_history`` row: a turn number written
# the way ``str(int)`` writes it (so "01" cannot collide with "1") that fits an
# INTEGER. The migration's backfill uses the same pattern.
TURN_KEY_PATTERN = "^(0|[1-9][0-9]{0,8})$"


def turn_history_key(key: Any) -> Optional[int]:
    """``key`` as a turn number, or None when it is not one (only possible in a
    hand-edited import)."""
    return int(key) if re.fullmatch(TURN_KEY_PATTERN, str(key)) else None


def upsert_turn_history(
    session: Any,
    *,
    game_id: int,
    turn_number: int,
    phase_code: Optional[str],
    orders: Optional[Dict[str, Any]] = None,
    resolution: Optional[Dict[str, Any]] = None,
) -> None:
    """Write turn ``turn_number``'s ``game_turn_history`` row in the caller's
    transaction. Only the given parts are set on an existing row (a replayed
    turn after a restore replaces them); ``phase_code`` is kept when null."""
    values: Dict[str, Any] = {}
    if phase_code is not None:
        values["phase_code"] = phase_code
    if orders is not None:
        values["orders"] = orders
    if resolution is not None:
        values["resolution"] = resolution
    stmt = pg_insert(GameTurnHistoryModel).values(
        game_id=game_id, turn_number=turn_number, created_at=utcnow_naive(), **values
    )
    if values:
        stmt = stmt.on_conflict_do_update(constraint="uq_game_turn_history_game_turn", set_=values)
    else:
        stmt = stmt.on_conflict_do_nothing(constraint="uq_game_turn_history_game_turn")
    session.execute(stmt)


class MessageModel(Base):
    """Messages table (for diplomatic communication)"""
    __tablename__ = 'messages'
    
    id = Column(Integer, primary_key=True)
    game_id = Column(Integer, ForeignKey('games.id', ondelete='CASCADE'), nullable=False)
    sender_user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    recipient_power = Column(String(20), nullable=True)
    text = Column(Text, nullable=False)  # Actual column name is 'text', not 'content'
    timestamp = Column(DateTime, nullable=False)  # Actual column name is 'timestamp', not 'created_at'
    # The game phase this message was *written* in (``S1901M``), so a game log
    # can answer "what was said during F1902M". Resolved from ``timestamp``
    # (which is the composed-at time, not the arrival time -- see
    # ``api.client_timestamp``), so a message the bot queued across a phase
    # boundary is attributed to the phase the player was actually looking at.
    # NULL for messages written before this column existed, and whenever the
    # phase cannot be determined.
    phase_code = Column(String(10), nullable=True)
    # A rumour: a broadcast sent anonymously. ``sender_user_id`` is still
    # stored (for the record), but no read path shows it to anyone other than
    # the sender -- see ``GET /games/{id}/messages``. (``sa_false()``, not
    # ``text("false")``: in this class body ``text`` is the column above.)
    anonymous = Column(Boolean, nullable=False, default=False, server_default=sa_false())

    # Constraints and indexes
    __table_args__ = (
        Index('ix_messages_game', 'game_id'),
    )
    
    # Relationships
    game = relationship("GameModel", back_populates="messages")
    sender = relationship("UserModel", foreign_keys=[sender_user_id], back_populates="messages_sent")
    # Note: recipient_user_id doesn't exist in database schema, only recipient_power


def create_database_schema(database_url: str):
    """Create the complete database schema"""
    engine = create_engine(database_url)
    # Create all tables - this auto-commits in SQLAlchemy
    Base.metadata.create_all(engine)
    
    # Ensure all columns exist (handle case where table exists but columns are missing)
    # This is a safety check for columns that might have been added to models after table creation
    inspector_instance = inspect(engine)
    table_names = inspector_instance.get_table_names()
    
    with engine.begin() as conn:
        if 'users' in table_names:
            users_columns = [col['name'] for col in inspector_instance.get_columns('users')]
            
            # Add missing columns if they don't exist
            if 'is_active' not in users_columns:
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN is_active BOOLEAN DEFAULT true"))
                    conn.execute(text("UPDATE users SET is_active = true WHERE is_active IS NULL"))
                    conn.execute(text("ALTER TABLE users ALTER COLUMN is_active SET NOT NULL"))
                except SQLAlchemyError:
                    # If column already exists or other error, continue
                    pass
            
            if 'created_at' not in users_columns:
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN created_at TIMESTAMP"))
                    conn.execute(text("UPDATE users SET created_at = timezone('UTC', now()) WHERE created_at IS NULL"))
                    conn.execute(text("ALTER TABLE users ALTER COLUMN created_at SET NOT NULL"))
                    conn.execute(text("ALTER TABLE users ALTER COLUMN created_at SET DEFAULT timezone('UTC', now())"))
                except SQLAlchemyError:
                    pass
            
            if 'updated_at' not in users_columns:
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN updated_at TIMESTAMP"))
                    conn.execute(text("UPDATE users SET updated_at = timezone('UTC', now()) WHERE updated_at IS NULL"))
                    conn.execute(text("ALTER TABLE users ALTER COLUMN updated_at SET NOT NULL"))
                    conn.execute(text("ALTER TABLE users ALTER COLUMN updated_at SET DEFAULT timezone('UTC', now())"))
                except SQLAlchemyError:
                    pass
        
        # Force a commit by executing a simple query
        conn.execute(text("SELECT 1"))
    
    # Dispose engine to ensure all connections are closed
    engine.dispose()
    # Return a new engine for the caller to use
    return create_engine(database_url)



def get_session_factory(database_url: str):
    """Get a session factory for database operations.

    ``pool_pre_ping`` tests a pooled connection before handing it out, so one that
    Postgres closed (a Postgres restart while the API keeps running) is replaced
    instead of failing the request with ``server closed the connection unexpectedly``.
    """
    engine = create_engine(database_url, pool_pre_ping=True)
    return sessionmaker(bind=engine)

