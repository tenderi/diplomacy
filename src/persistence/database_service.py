"""
Database service for Diplomacy game engine.

This module provides database operations using the new data models and schema
to ensure proper data integrity and consistency.
"""

from dataclasses import dataclass
from typing import Callable, List, Optional, Dict, Any, Tuple
from datetime import datetime, timezone, timedelta
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy import delete, text, or_, update
from sqlalchemy import func as sa_func
import hashlib
import logging
from .database import (
    GameModel, PlayerModel, MapSnapshotModel, MessageModel, UserModel, LinkCodeModel, PasswordResetTokenModel,
    WaitingListModel, BotOutboxModel, IdempotencyKeyModel, FeedbackModel,
    get_session_factory,
    upsert_map_snapshot,
    utcnow_naive,
)

# How long a stored idempotent response and a delivered outbox row are kept
# before the scheduler purges them. A queued bot request older than this has
# long since been delivered or reported as failed to the player.
IDEMPOTENCY_RETENTION_DAYS = 7
OUTBOX_DELIVERED_RETENTION_DAYS = 7
# ``idempotency_keys.status_code`` of a key reserved by a request still running
# (no HTTP status is 0). A reservation older than ``IDEMPOTENCY_STALE_AFTER``
# belongs to a worker that died mid-request, and the next request takes it over.
IDEMPOTENCY_PENDING_STATUS = 0
IDEMPOTENCY_STALE_AFTER = timedelta(minutes=5)

# Called (no arguments) after every committed ``bot_outbox`` insert in this
# process. The ``/bot/outbox`` long-poll registers one to wake its waiters;
# persistence knows nothing about who listens.
_bot_outbox_listeners: List[Callable[[], None]] = []


def add_bot_outbox_listener(listener: Callable[[], None]) -> None:
    """Call ``listener`` after each ``enqueue_bot_notification`` commit."""
    if listener not in _bot_outbox_listeners:
        _bot_outbox_listeners.append(listener)


@dataclass(frozen=True)
class DeadlineProposalChange:
    """What ``modify_deadline_proposal``'s callback decided: the proposal to
    store (``None`` clears it), the caller's ``result`` to hand back, and
    whether to set the game's deadline and to what (``None`` clears it)."""

    proposal: Optional[Dict[str, Any]]
    result: Dict[str, Any]
    set_deadline: bool = False
    deadline: Optional[datetime] = None


class DummySeatError(Exception):
    """The seat a join would take is a civil-disorder dummy (W9): refused by
    ``create_player``/``claim_vacant_seat`` with ``refuse_dummy``."""

    def __init__(self, power: str) -> None:
        super().__init__(f"{power} is a civil-disorder dummy")
        self.power = power


class SeatHeldError(Exception):
    """The user a seat write names already holds another seat in that game
    (``player_id``, ``power``): one person, one power. Raised by
    ``create_player``/``claim_vacant_seat``, decided under the game-row lock."""

    def __init__(self, player_id: int, power: str) -> None:
        super().__init__(f"already seated as {power}")
        self.player_id = player_id
        self.power = power


def _held_seat(session: Session, game_id: int, user_id: int) -> Optional[PlayerModel]:
    """The seat ``user_id`` holds in ``game_id`` (the earliest, should there be two)."""
    return (
        session.query(PlayerModel)
        .filter_by(game_id=game_id, user_id=user_id)
        .order_by(PlayerModel.id)
        .first()
    )


def _lock_game_for_seat(
    session: Session, game_id: int, power: str, user_id: Optional[int], *, refuse_dummy: bool
) -> None:
    """Take the game's row ``FOR UPDATE`` before a seat write, then decide under
    it: ``DummySeatError`` if ``refuse_dummy`` and ``power`` is one of its
    dummies, ``SeatHeldError`` if ``user_id`` already holds a seat in the game.

    ``GameRepo.modify_dummy_powers`` takes the same lock and reads the seats
    under it, so a join and a dummy toggle on one seat serialize: whichever
    commits second sees the other (CC3). Every seat write naming a user takes
    it too, so two joins by one user serialize and the second sees the first's
    seat (DY1) -- a check before the lock let a double-click seat one user in
    two powers. The game row is locked before any player row is written, the
    one lock order all of them use."""
    row = session.query(GameModel).filter_by(id=game_id).with_for_update().first()
    if refuse_dummy and row is not None and power in (row.dummy_powers or []):
        raise DummySeatError(power)
    if user_id is not None:
        held = _held_seat(session, game_id, user_id)
        if held is not None:
            raise SeatHeldError(int(held.id), str(held.power_name))


def _commit_seat(session: Session, game_id: int, user_id: Optional[int]) -> None:
    """Commit a seat write; an ``IntegrityError`` from ``uq_players_game_user``
    (a writer that skipped the lock) becomes ``SeatHeldError``, any other
    (``uq_game_power``: the power was taken) propagates."""
    try:
        session.commit()
    except IntegrityError as e:
        session.rollback()
        held = _held_seat(session, game_id, user_id) if user_id is not None else None
        if held is None:
            raise
        raise SeatHeldError(int(held.id), str(held.power_name)) from e


class ChannelTakenError(Exception):
    """The Telegram group already belongs to another game (``game_id``), and
    the caller may not take it away (``link_game_to_channel``)."""

    def __init__(self, game_id: str) -> None:
        super().__init__(f"The group already belongs to game {game_id}")
        self.game_id = game_id


def _naive_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Naive UTC for a ``TIMESTAMP`` column (see ``update_game_deadline``)."""
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _secret_hash(secret: str) -> str:
    """The stored form of a reset token or link code: ``sha256`` of the stripped value, hex.

    Both secrets are random (384 and 48 bits) and short-lived, so a plain hash is
    enough: a database or backup leak no longer yields a usable link (EU-L3).
    """
    return hashlib.sha256(secret.strip().encode("utf-8")).hexdigest()


class DatabaseService:
    """Service for database operations"""
    
    def __init__(self, database_url: str):
        self.session_factory = get_session_factory(database_url)
        self.logger = logging.getLogger("diplomacy.persistence.database_service")
    
    # --- Users ---
    def get_user_by_telegram_id(self, telegram_id: str) -> Optional[UserModel]:
        with self.session_factory() as session:
            # telegram_id is stored as VARCHAR in database, query as string
            return session.query(UserModel).filter_by(telegram_id=str(telegram_id)).first()

    def get_user_by_id(self, user_id: int) -> Optional[UserModel]:
        with self.session_factory() as session:
            return session.query(UserModel).filter_by(id=user_id).first()

    def create_user(self, telegram_id: str, nickname: Optional[str] = None) -> UserModel:
        """A Telegram account. No name is taken from Telegram; ``nickname`` is only
        ever one the player chose (``set_nickname``)."""
        with self.session_factory() as session:
            user = UserModel(
                telegram_id=str(telegram_id),
                nickname=nickname,
                is_active=True,
            )
            session.add(user)
            session.commit()
            session.refresh(user)
            return user

    def nickname_taken(self, nickname: str, except_user_id: Optional[int] = None) -> bool:
        """Whether another account already uses ``nickname``, ignoring case."""
        with self.session_factory() as session:
            q = session.query(UserModel.id).filter(sa_func.lower(UserModel.nickname) == nickname.lower())
            if except_user_id is not None:
                q = q.filter(UserModel.id != except_user_id)
            return q.first() is not None

    def set_nickname(self, user_id: int, nickname: Optional[str]) -> None:
        """Set (or, with ``None``, clear) a user's nickname. Raises ``ValueError`` if
        the user does not exist; the unique index raises ``IntegrityError`` if
        another account took the nickname meanwhile."""
        with self.session_factory() as session:
            user = session.query(UserModel).filter_by(id=user_id).first()
            if not user:
                raise ValueError(f"User {user_id} not found")
            user.nickname = nickname
            session.commit()

    def get_user_by_email(self, email: str) -> Optional[UserModel]:
        with self.session_factory() as session:
            return session.query(UserModel).filter_by(email=email.strip().lower()).first()

    def create_user_with_password(
        self,
        email: str,
        password_hash: str,
        nickname: Optional[str] = None,
    ) -> UserModel:
        with self.session_factory() as session:
            user = UserModel(
                email=email.strip().lower(),
                password_hash=password_hash,
                nickname=nickname,
                telegram_id=None,
                is_active=True,
            )
            session.add(user)
            session.commit()
            session.refresh(user)
            return user

    def set_user_telegram_id(self, user_id: int, telegram_id: str) -> None:
        with self.session_factory() as session:
            user = session.query(UserModel).filter_by(id=user_id).first()
            if not user:
                raise ValueError(f"User {user_id} not found")
            user.telegram_id = str(telegram_id)
            session.commit()

    def merge_web_login_into_telegram_account(self, web_user_id: int, telegram_user_id: int) -> bool:
        """Give a Telegram-only account the web login of a fresh web account, then
        delete the web account. ``True`` if merged, ``False`` if it is not safe.

        The usual way to arrive here: someone plays through the bot first (which
        creates a Telegram-only account holding their seats), later registers on the
        web, and links. The link proves they own both, but the Telegram is already
        on the first account, so linking alone could never succeed. Merging the
        other way round would mean moving every seat, message and history row.

        Safe only when the Telegram account has no web login of its own, and the web
        account has no Telegram, no seats and no messages -- i.e. it holds nothing
        but its credentials. The games it created and the feedback it sent are
        re-pointed; its link codes and reset tokens are deleted with it. Both rows are locked for the duration.
        """
        with self.session_factory() as session:
            rows = {
                u.id: u
                for u in session.query(UserModel)
                .filter(UserModel.id.in_([web_user_id, telegram_user_id]))
                .with_for_update()
                .populate_existing()
            }
            web, tg = rows.get(web_user_id), rows.get(telegram_user_id)
            if web is None or tg is None or web_user_id == telegram_user_id:
                return False
            if tg.email or tg.password_hash or web.telegram_id or not web.email:
                return False
            for model, column in (
                (PlayerModel, PlayerModel.user_id),
                (MessageModel, MessageModel.sender_user_id),
            ):
                if session.query(model).filter(column == web_user_id).first() is not None:
                    return False
            session.query(GameModel).filter(GameModel.created_by_user_id == web_user_id).update(
                {GameModel.created_by_user_id: telegram_user_id}, synchronize_session=False
            )
            session.query(FeedbackModel).filter(FeedbackModel.user_id == web_user_id).update(
                {FeedbackModel.user_id: telegram_user_id}, synchronize_session=False
            )
            email, password_hash, nickname = web.email, web.password_hash, web.nickname
            # The reset-token backref has no ORM cascade (it would try to null a
            # NOT NULL column), so clear it explicitly; link codes do cascade.
            session.query(PasswordResetTokenModel).filter(
                PasswordResetTokenModel.user_id == web_user_id
            ).delete(synchronize_session=False)
            session.delete(web)  # frees the unique email before it moves
            session.flush()
            tg.email, tg.password_hash = email, password_hash
            if not tg.nickname and nickname:
                tg.nickname = nickname  # the web one was freed with its row
            tg.updated_at = utcnow_naive()
            session.commit()
            return True

    def unlink_telegram(self, user_id: int) -> None:
        """Clear telegram_id for the user (unlink Telegram account)."""
        with self.session_factory() as session:
            user = session.query(UserModel).filter_by(id=user_id).first()
            if not user:
                raise ValueError(f"User {user_id} not found")
            user.telegram_id = None
            session.commit()

    def create_link_code(
        self, user_id: int, ttl_minutes: int = 10, code: Optional[str] = None
    ) -> Tuple[str, datetime]:
        """Issue a one-time Telegram link code; the user's older codes stop working.

        Only ``sha256(code)`` is stored (EU-L3), so the returned code is the one
        place the plaintext exists.
        """
        import secrets as _secrets
        if code is None:
            # 6 bytes → 8 base64url chars (~48 bits entropy)
            code = _secrets.token_urlsafe(6)
        expires_at = utcnow_naive() + timedelta(minutes=ttl_minutes)
        with self.session_factory() as session:
            session.execute(delete(LinkCodeModel).where(LinkCodeModel.user_id == user_id))
            session.add(LinkCodeModel(user_id=user_id, code=_secret_hash(code), expires_at=expires_at))
            session.commit()
            return code, expires_at

    def consume_link_code(self, code: str) -> Optional[int]:
        """Use a link code once: delete it if live and return its user_id, else None.

        A single ``DELETE … RETURNING``, so two concurrent requests cannot both use it.
        """
        with self.session_factory() as session:
            user_id = session.execute(
                delete(LinkCodeModel)
                .where(LinkCodeModel.code == _secret_hash(code), LinkCodeModel.expires_at > utcnow_naive())
                .returning(LinkCodeModel.user_id)
            ).scalar_one_or_none()
            session.commit()
            return int(user_id) if user_id is not None else None

    def create_password_reset_token(self, user_id: int, ttl_minutes: int = 60) -> str:
        """Create a one-time password reset token. Returns the token string.

        The user's older tokens are deleted (one live token per user), and only
        ``sha256(token)`` is stored (EU-L3).
        """
        import secrets
        token = secrets.token_urlsafe(48)
        expires_at = utcnow_naive() + timedelta(minutes=ttl_minutes)
        with self.session_factory() as session:
            session.execute(delete(PasswordResetTokenModel).where(PasswordResetTokenModel.user_id == user_id))
            session.add(PasswordResetTokenModel(user_id=user_id, token=_secret_hash(token), expires_at=expires_at))
            session.commit()
            return token

    def consume_password_reset_token(self, token: str) -> Optional[int]:
        """Use a reset token once: return its user_id, or None if unknown or expired.

        Deleted with ``DELETE … RETURNING`` (two concurrent requests cannot both
        use it), together with any other reset token of the same user.
        """
        with self.session_factory() as session:
            user_id = session.execute(
                delete(PasswordResetTokenModel)
                .where(
                    PasswordResetTokenModel.token == _secret_hash(token),
                    PasswordResetTokenModel.expires_at > utcnow_naive(),
                )
                .returning(PasswordResetTokenModel.user_id)
            ).scalar_one_or_none()
            if user_id is not None:
                session.execute(delete(PasswordResetTokenModel).where(PasswordResetTokenModel.user_id == user_id))
            session.commit()
            return int(user_id) if user_id is not None else None

    def set_user_password(self, user_id: int, password_hash: str) -> None:
        """Update password_hash for the user."""
        with self.session_factory() as session:
            user = session.query(UserModel).filter_by(id=user_id).first()
            if not user:
                raise ValueError(f"User {user_id} not found")
            user.password_hash = password_hash
            session.commit()

    def set_user_active(self, user_id: int, active: bool) -> None:
        """Activate or deactivate an account. An inactive user cannot log in,
        refresh, or use a bearer token issued before the change."""
        with self.session_factory() as session:
            user = session.query(UserModel).filter_by(id=user_id).first()
            if not user:
                raise ValueError(f"User {user_id} not found")
            user.is_active = active
            if not active:
                # A SQL expression, not a Python read-modify-write: concurrent bumps all count.
                user.token_version = UserModel.token_version + 1
            session.commit()

    def bump_token_version(self, user_id: int) -> int:
        """Invalidate every access and refresh token issued to the user so far
        (EU-M1): tokens carry the version as their ``tv`` claim and a mismatch is
        rejected. Returns the new version. Atomic in SQL, so two concurrent bumps
        both count."""
        with self.session_factory() as session:
            new_version = session.execute(
                update(UserModel)
                .where(UserModel.id == user_id)
                .values(token_version=UserModel.token_version + 1)
                .returning(UserModel.token_version)
            ).scalar()
            if new_version is None:
                raise ValueError(f"User {user_id} not found")
            session.commit()
            return int(new_version)

    def get_user_count(self) -> int:
        with self.session_factory() as session:
            return session.query(UserModel).count()
    
    # --- Channel Management ---
    def link_game_to_channel(
        self, 
        game_id: str, 
        channel_id: str, 
        channel_name: Optional[str] = None,
        settings: Optional[Dict[str, Any]] = None,
        *,
        displacer_user_id: Optional[int] = None,
        any_displacer: bool = False,
    ) -> Optional[str]:
        """Link a Telegram group to a game, moving the group's link if it had one.

        A group belongs to at most one game (the partial unique index
        ``uq_games_channel_id``): any other game linked to ``channel_id`` is
        unlinked in the same transaction. Returns that game's ``game_id``, or
        None when the group had no other game.

        Moving a link takes the group away from the game that had it -- which
        then turns up in the public list and loses its group-only join rule --
        so only a player of that game may (``displacer_user_id`` seated in it),
        or anyone when ``any_displacer`` (an admin). Otherwise raises
        ``ChannelTakenError``. Decided on the rows locked here, not on an
        earlier read. Two links racing for an unlinked group: the second
        commit fails on the index (``IntegrityError``).
        """
        with self.session_factory() as session:
            game_model = self._get_game_model_by_game_id_string(session, game_id)
            if not game_model:
                raise ValueError(f"Game {game_id} not found")

            replaced: Optional[str] = None
            others = (
                session.query(GameModel)
                .filter(GameModel.channel_id == channel_id, GameModel.id != game_model.id)
                .with_for_update()
                .populate_existing()
                .all()
            )
            for other in others:
                if not any_displacer and (
                    displacer_user_id is None
                    or session.query(PlayerModel)
                    .filter_by(game_id=other.id, user_id=int(displacer_user_id))
                    .first() is None
                ):
                    raise ChannelTakenError(str(other.game_id))
            for other in others:
                replaced = str(other.game_id)
                other.channel_id = None
                other.channel_settings = None
                other.updated_at = utcnow_naive()
            # The old link must be gone before this game takes the group, or
            # the unique index refuses the UPDATE below.
            session.flush()

            # A copy: an in-place change to the JSON value is not detected.
            current_settings = dict(game_model.channel_settings or {})
            if settings:
                current_settings.update(settings)
            if channel_name:
                current_settings["channel_name"] = channel_name
            game_model.channel_id = channel_id
            if current_settings:
                game_model.channel_settings = current_settings
            game_model.updated_at = utcnow_naive()
            session.commit()
            return replaced

    def get_game_by_channel(self, channel_id: str) -> Optional[Dict[str, Any]]:
        """The game linked to Telegram group ``channel_id`` as ``{"game_id",
        "channel_name", "status", "phase_code"}``, or None when the group has no game."""
        with self.session_factory() as session:
            game_model = session.query(GameModel).filter(GameModel.channel_id == str(channel_id)).first()
            if game_model is None:
                return None
            return {
                "game_id": str(game_model.game_id),
                "channel_name": (game_model.channel_settings or {}).get("channel_name"),
                "status": str(game_model.status),
                "phase_code": str(game_model.phase_code),
            }

    def migrate_channel(self, old_chat_id: str, new_chat_id: str) -> List[str]:
        """Move every game linked to chat ``old_chat_id`` to ``new_chat_id`` (a group
        Telegram upgraded to a supergroup), and re-address that chat's undelivered
        group posts. Returns the moved games' ``game_id`` strings, empty when the
        old chat had none. Raises ``IntegrityError`` when ``new_chat_id`` is already
        linked to another game (``uq_games_channel_id``)."""
        old_chat_id, new_chat_id = str(old_chat_id), str(new_chat_id)
        with self.session_factory() as session:
            games = (
                session.query(GameModel)
                .filter(GameModel.channel_id == old_chat_id)
                .with_for_update()
                .populate_existing()
                .all()
            )
            for game_model in games:
                game_model.channel_id = new_chat_id
                game_model.updated_at = utcnow_naive()
            moved = [str(g.game_id) for g in games]
            if moved:
                session.query(BotOutboxModel).filter(
                    BotOutboxModel.telegram_id == old_chat_id,
                    BotOutboxModel.delivered_at.is_(None),
                    BotOutboxModel.kind.like("channel_%"),
                ).update({BotOutboxModel.telegram_id: new_chat_id}, synchronize_session=False)
            session.commit()
            return moved

    def unlink_game_from_channel(self, game_id: str) -> None:
        """Unlink a Telegram channel from a game."""
        with self.session_factory() as session:
            game_model = self._get_game_model_by_game_id_string(session, game_id)
            if not game_model:
                raise ValueError(f"Game {game_id} not found")
            
            game_model.channel_id = None
            game_model.channel_settings = None
            game_model.updated_at = utcnow_naive()
            session.commit()
    
    def get_game_channel_info(self, game_id: str) -> Optional[Dict[str, Any]]:
        """Get channel information for a game."""
        with self.session_factory() as session:
            game_model = self._get_game_model_by_game_id_string(session, game_id)
            if not game_model or not game_model.channel_id:
                return None
            
            settings = game_model.channel_settings or {}
            
            return {
                "channel_id": game_model.channel_id,
                "channel_name": settings.get("channel_name"),
                "settings": settings
            }
    
    def update_game_channel_settings(self, game_id: str, settings: Dict[str, Any]) -> None:
        """Update channel settings for a game."""
        with self.session_factory() as session:
            game_model = self._get_game_model_by_game_id_string(session, game_id)
            if not game_model:
                raise ValueError(f"Game {game_id} not found")
            
            if not game_model.channel_id:
                raise ValueError(f"Game {game_id} is not linked to a channel")
            
            current_settings = dict(game_model.channel_settings or {})
            current_settings.update(settings)
            game_model.channel_settings = current_settings
            game_model.updated_at = utcnow_naive()
            session.commit()

    # --- Players ---
    def create_player(
        self, game_id: int, power: str, user_id: Optional[int] = None, *, refuse_dummy: bool = False
    ) -> PlayerModel:
        """Insert a seat row. ``refuse_dummy`` (a join) raises ``DummySeatError``
        if ``power`` is a dummy; ``SeatHeldError`` if ``user_id`` already holds
        a seat in the game. Both are decided under the game-row lock
        (``_lock_game_for_seat``). ``IntegrityError`` if ``power`` is taken."""
        with self.session_factory() as session:
            _lock_game_for_seat(session, game_id, power, user_id, refuse_dummy=refuse_dummy)
            player = PlayerModel(game_id=game_id, power_name=power, user_id=user_id, is_active=True)
            session.add(player)
            _commit_seat(session, game_id, user_id)
            session.refresh(player)
            return player

    def get_players_by_game_id(self, game_id: int) -> List[PlayerModel]:
        with self.session_factory() as session:
            return session.query(PlayerModel).filter_by(game_id=game_id).all()

    # --- Waiting list (automatic game matching) ---
    def add_to_waiting_list(self, telegram_id: str) -> bool:
        """Queue a player. Returns ``False`` if they were already queued.

        ``telegram_id`` is UNIQUE, so this is idempotent by construction: a
        repeated ``/wait`` cannot claim two slots in the same game.
        """
        with self.session_factory() as session:
            existing = (
                session.query(WaitingListModel)
                .filter_by(telegram_id=str(telegram_id))
                .first()
            )
            if existing is not None:
                return False
            session.add(
                WaitingListModel(
                    telegram_id=str(telegram_id),
                    joined_at=utcnow_naive(),
                )
            )
            session.commit()
            return True

    def remove_from_waiting_list(self, telegram_id: str) -> bool:
        """Dequeue a player. Returns ``False`` if they weren't queued."""
        with self.session_factory() as session:
            deleted = (
                session.query(WaitingListModel)
                .filter_by(telegram_id=str(telegram_id))
                .delete(synchronize_session=False)
            )
            session.commit()
            return bool(deleted)

    def get_waiting_list(self) -> List[str]:
        """Everyone queued (Telegram ids), longest-waiting first."""
        with self.session_factory() as session:
            rows = (
                session.query(WaitingListModel.telegram_id)
                .order_by(WaitingListModel.joined_at, WaitingListModel.id)
                .all()
            )
        return [str(r[0]) for r in rows]

    def count_waiting_list(self) -> int:
        with self.session_factory() as session:
            return session.query(WaitingListModel).count()

    def claim_waiting_list_entries(self, count: int) -> List[str]:
        """Atomically remove and return the ``count`` longest-waiting entries.

        Returns ``[]`` (claiming nothing) unless at least ``count`` are queued.

        **This is the fix for G5's orphan-game bug.** The old bot-side code read
        ``waiting_list[:required_size]``, created a game, joined players in a
        loop, and only then ``clear()``ed the list -- so any failure inside the
        loop left an orphan game with a partial roster *and* an uncleared queue,
        and the next ``/wait`` tripped the threshold again and minted another
        orphan. Claiming first means a failure downstream can re-queue exactly
        the players it took (see ``requeue_waiting_list_entries``) and can never
        mint a second game from the same entries. ``clear()`` also dropped an 8th
        queued player; taking exactly ``count`` holds them for the next game.

        ``FOR UPDATE`` serialises two workers racing to fill the same queue: the
        loser sees the rows already gone and claims nothing.
        """
        if count <= 0:
            return []
        with self.session_factory() as session:
            rows = (
                session.query(WaitingListModel)
                .order_by(WaitingListModel.joined_at, WaitingListModel.id)
                .limit(count)
                .with_for_update()
                .all()
            )
            if len(rows) < count:
                session.rollback()
                return []
            claimed = [str(r.telegram_id) for r in rows]
            for row in rows:
                session.delete(row)
            session.commit()
        return claimed

    def requeue_waiting_list_entries(self, entries: List[str]) -> None:
        """Put claimed entries back after a failed game creation.

        Re-inserted at the *front* of the queue (``joined_at`` preserved is not
        possible once deleted, so the original wait is approximated by backdating
        below the current minimum) so players who were nearly in a game are not
        sent to the back of the line for a server-side failure.
        """
        if not entries:
            return
        with self.session_factory() as session:
            earliest = session.query(
                sa_func.min(WaitingListModel.joined_at)
            ).scalar()
            base = earliest or utcnow_naive()
            for offset, telegram_id in enumerate(entries):
                already = (
                    session.query(WaitingListModel)
                    .filter_by(telegram_id=str(telegram_id))
                    .first()
                )
                if already is not None:
                    continue
                session.add(
                    WaitingListModel(
                        telegram_id=str(telegram_id),
                        # microseconds before the current head, order preserved
                        joined_at=base - timedelta(microseconds=len(entries) - offset),
                    )
                )
            session.commit()

    def clear_waiting_list(self) -> int:
        """Empty the queue. Returns how many entries were removed (admin/test use)."""
        with self.session_factory() as session:
            deleted = session.query(WaitingListModel).delete(synchronize_session=False)
            session.commit()
            return int(deleted)

    def get_player_telegram_ids(self, game_id: int) -> List[str]:
        """Every linked Telegram ID among a game's players, for notification fan-out.

        ``telegram_id`` lives on ``UserModel``, **not** ``PlayerModel`` -- which is
        exactly the trap that made ``api/shared.py``'s ``notify_players`` a silent
        no-op for the whole life of the notification system: it iterated
        ``PlayerModel`` rows and read ``getattr(player, 'telegram_id', None)``, a
        column that does not exist there, so the guard was unconditionally false
        and no Telegram DM was ever sent for any event. This method exists so no
        caller has to remember the join.

        Players with no linked user, or a user who has not linked Telegram, are
        omitted rather than yielding ``None``. The order is seat order
        (``players.id``), so every fan-out goes out in the same order.
        """
        with self.session_factory() as session:
            rows = (
                session.query(UserModel.telegram_id)
                .join(PlayerModel, PlayerModel.user_id == UserModel.id)
                .filter(PlayerModel.game_id == game_id)
                .filter(UserModel.telegram_id.isnot(None))
                .order_by(PlayerModel.id)  # seat order: the fan-out must not follow the heap
                .all()
            )
        return [str(r[0]) for r in rows if r[0] is not None and str(r[0]) != ""]

    def get_player_powers_by_telegram_id(self, game_id: int) -> Dict[str, List[str]]:
        """``get_player_telegram_ids``, keyed: each linked Telegram ID -> the
        powers that user holds in the game (sorted), for notifications that
        differ by power."""
        with self.session_factory() as session:
            rows = (
                session.query(UserModel.telegram_id, PlayerModel.power_name)
                .join(PlayerModel, PlayerModel.user_id == UserModel.id)
                .filter(PlayerModel.game_id == game_id)
                .filter(UserModel.telegram_id.isnot(None))
                .order_by(PlayerModel.id)  # seat order: the fan-out must not follow the heap
                .all()
            )
        out: Dict[str, List[str]] = {}
        for telegram_id, power in rows:
            if telegram_id is None or str(telegram_id) == "":
                continue
            out.setdefault(str(telegram_id), []).append(str(power).upper())
        return {tg: sorted(powers) for tg, powers in out.items()}

    def get_players_by_user_id(self, user_id: int) -> List[PlayerModel]:
        with self.session_factory() as session:
            # Only return active players (user_id is not None and is_active is True)
            return session.query(PlayerModel).filter_by(user_id=user_id, is_active=True).all()

    def get_player_by_game_id_and_user_id(self, game_id: int, user_id: int) -> Optional[PlayerModel]:
        with self.session_factory() as session:
            return session.query(PlayerModel).filter_by(game_id=game_id, user_id=user_id).first()

    def get_player_by_game_id_and_power(self, game_id: int | str, power: str) -> Optional[PlayerModel]:
        """Get player by game_id (can be numeric id or string game_id) and power.

        ``power`` is matched case-insensitively: ``create_player`` stores it
        upper-cased, and every route that takes a power from a request body
        (orders, draw vote, concede, private message) resolves the seat through
        here, so ``"france"`` must find FRANCE rather than "Player not found".
        """
        power = power.upper()
        with self.session_factory() as session:
            # If game_id is string, look up the numeric id first
            if isinstance(game_id, str):
                from sqlalchemy import text
                # Use raw SQL with explicit cast to ensure string comparison
                result = session.execute(
                    text("SELECT id FROM games WHERE game_id = CAST(:game_id AS VARCHAR)"),
                    {"game_id": game_id}
                ).first()
                if not result:
                    return None
                game_id_int = result.id
            else:
                game_id_int = game_id
            return session.query(PlayerModel).filter_by(game_id=game_id_int, power_name=power).first()


    def assign_player_seat(self, player_id: int, user_id: Optional[int], is_active: bool) -> bool:
        """Set who holds a power's seat, in one committed session.

        ``(None, False)`` vacates it (quit, admin mark-inactive). Filling a
        vacant seat goes through ``claim_vacant_seat``, which cannot take one
        somebody else just filled. Returns ``False`` if no such player row.

        Exists because both ``/quit`` and ``/replace`` used to assign
        ``player.user_id`` on the *detached* row ``get_player_by_game_id_and_power``
        returns and then call the no-op ``commit()`` -- so ``is_active`` (written
        through the since-removed ``update_player_is_active``) changed and ``user_id`` silently did
        not. A quitter therefore still held the power (orders, votes, concede all
        authorized), the seat could never be replaced ("already assigned"), and a
        replacement would have flipped ``is_active`` without taking the seat.
        """
        with self.session_factory() as session:
            player = session.query(PlayerModel).filter_by(id=player_id).first()
            if player is None:
                return False
            player.user_id = user_id
            player.is_active = is_active
            session.commit()
            return True

    def claim_vacant_seat(self, player_id: int, user_id: int, *, refuse_dummy: bool = False) -> bool:
        """Give a vacant seat to ``user_id`` -- only if it is still vacant.

        One conditional ``UPDATE ... WHERE user_id IS NULL``: two players taking
        the same vacated seat at once both used to succeed (check, then an
        unconditional ``assign_player_seat``), the second silently replacing the
        first, who had been told they joined. Returns whether this call got it.
        ``refuse_dummy`` raises ``DummySeatError`` if the seat's power is a
        dummy, and ``SeatHeldError`` is raised if ``user_id`` already holds
        another seat in the game, both decided under the game-row lock
        (``create_player``).
        """
        with self.session_factory() as session:
            seat = session.query(PlayerModel).filter_by(id=player_id).first()
            if seat is None:
                return False
            game_id = int(seat.game_id)
            _lock_game_for_seat(session, game_id, str(seat.power_name), user_id, refuse_dummy=refuse_dummy)
            claimed = (
                session.query(PlayerModel)
                .filter(PlayerModel.id == player_id, PlayerModel.user_id.is_(None))
                .update({PlayerModel.user_id: user_id, PlayerModel.is_active: True}, synchronize_session=False)
            )
            _commit_seat(session, game_id, user_id)
            return claimed == 1

    # --- Games ---
    def get_game_by_id(self, game_id: int) -> Optional[GameModel]:
        with self.session_factory() as session:
            return session.query(GameModel).filter_by(id=game_id).first()

    def _get_game_model_by_game_id_string(self, session: Session, game_id: str) -> Optional[GameModel]:
        """Helper to get GameModel by game_id string using raw SQL (handles VARCHAR column properly)."""
        from sqlalchemy import text
        game_id_str = str(game_id)
        # Use raw SQL with explicit CAST to ensure string comparison works
        result = session.execute(
            text("SELECT id FROM games WHERE game_id = CAST(:game_id AS VARCHAR)"),
            {"game_id": game_id_str}
        ).first()
        if result:
            # result is a Row object, access by index or column name
            numeric_id = result[0] if hasattr(result, '__getitem__') else getattr(result, 'id', None)
            if numeric_id:
                return session.query(GameModel).filter_by(id=numeric_id).first()
        return None

    def get_game_by_game_id(self, game_id: str | int) -> Optional[GameModel]:
        """Get game by game_id string (not numeric id)."""
        with self.session_factory() as session:
            return self._get_game_model_by_game_id_string(session, str(game_id))
    
    def game_read_access(self, game_id: str | int, user_id: Optional[int]) -> Optional[bool]:
        """May ``user_id`` (None: an anonymous caller) read game ``game_id``? (EU-M3)

        None when there is no such game. An open game is readable by anyone. A
        *restricted* game -- one linked to a Telegram group (``channel_id``) or
        with a join password -- only by its members: the user holding one of its
        seats now (an eliminated power keeps its seat; a player who quit or was
        replaced does not), and its creator. Narrow queries, not the whole row:
        every game read route asks this, the polled ones included.

        A route may resolve ``game_id`` either way the code base does: by the
        ``game_id`` string (``get_game_by_game_id``) or, failing that, as the
        numeric ``games.id`` (``GameRepo._row``, and routes that call
        ``int(game_id)``) -- so ``"01"``, ``" 1"`` and ``"+1"`` all reach game 1.
        The caller must therefore be allowed every row either lookup finds.
        """
        columns = (GameModel.id, GameModel.channel_id, GameModel.join_password_hash, GameModel.created_by_user_id)
        with self.session_factory() as session:
            rows = [session.query(*columns).filter(GameModel.game_id == str(game_id)).first()]
            try:
                numeric = int(game_id)
            except (TypeError, ValueError):
                numeric = None
            if numeric is not None and -2**31 <= numeric < 2**31:
                rows.append(session.query(*columns).filter(GameModel.id == numeric).first())
            found = [r for r in rows if r is not None]
            if not found:
                return None
            for row in found:
                if not row.channel_id and row.join_password_hash is None:
                    continue
                if user_id is None:
                    return False
                if row.created_by_user_id is not None and int(row.created_by_user_id) == int(user_id):
                    continue
                if session.query(PlayerModel.id).filter_by(game_id=int(row.id), user_id=int(user_id)).first() is None:
                    return False
            return True

    def get_all_games(self) -> List[GameModel]:
        with self.session_factory() as session:
            return session.query(GameModel).all()

    def count_unfinished_games_created_by(self, user_id: int, *, excluding_map: Optional[str]) -> int:
        """Games ``user_id`` created that are not completed, other than those on
        ``excluding_map`` (the bot's demo game): the count the per-user cap on
        running games is checked against (EU-M2)."""
        with self.session_factory() as session:
            query = session.query(GameModel).filter(
                GameModel.created_by_user_id == user_id, GameModel.status != 'completed'
            )
            if excluding_map is not None:
                query = query.filter(GameModel.map_name != excluding_map)
            return query.count()

    def get_game_count(self) -> int:
        with self.session_factory() as session:
            return session.query(GameModel).count()

    def get_games_with_deadlines_and_active_status(self) -> List[GameModel]:
        """Get all active games that may have deadlines."""
        with self.session_factory() as session:
            return session.query(GameModel).filter_by(status='active').all()

    def update_game_phase_length(self, game_id: int, phase_length_seconds: Optional[int]) -> None:
        """Set the phase length a caller can arm a deadline from via
        ``POST /games/{id}/deadline`` (seconds; NULL = 24 h default). Does not
        itself touch ``deadline`` -- nothing re-arms one automatically."""
        with self.session_factory() as session:
            game = session.query(GameModel).filter_by(id=game_id).first()
            if game is None:
                return
            game.phase_length_seconds = phase_length_seconds
            session.commit()

    def update_game_deadline_schedule(self, game_id: int, schedule: Optional[Dict[str, Any]]) -> None:
        """Set (or, with ``None``, remove) the game's weekly deadline schedule.
        Does not itself touch ``deadline``; the caller arms it."""
        with self.session_factory() as session:
            game = session.query(GameModel).filter_by(id=game_id).first()
            if game is None:
                return
            game.deadline_schedule = schedule
            session.commit()

    def get_pending_deadline_proposal(self, game_id: str) -> Optional[Dict[str, Any]]:
        """The in-flight deadline-change proposal for this game, or ``None`` if
        there isn't one (or the game doesn't exist)."""
        with self.session_factory() as session:
            game_model = self._get_game_model_by_game_id_string(session, game_id)
            if not game_model:
                return None
            return game_model.pending_deadline_proposal

    def modify_deadline_proposal(
        self,
        game_id: str,
        change: Callable[[Optional[Dict[str, Any]]], "DeadlineProposalChange"],
    ) -> "DeadlineProposalChange":
        """Apply ``change`` to the pending deadline proposal in one transaction,
        on the game row locked ``FOR UPDATE``; anything ``change`` raises rolls
        it back.

        Reading the proposal and writing it back in separate transactions lost
        one of two votes cast together (so a majority could be missed), and let
        two proposals both see "none pending". ``change`` returns the new
        proposal and, for an accepted one, the deadline to set -- written here in
        the same transaction, since a second write to the locked row from
        another session would wait on this one forever.
        """
        with self.session_factory() as session:
            found = self._get_game_model_by_game_id_string(session, game_id)
            if not found:
                raise ValueError(f"game {game_id} not found")
            # populate_existing: ``found`` is already in this session's identity
            # map, and without it the locked read hands back that stale copy.
            game_model = (
                session.query(GameModel).filter_by(id=found.id).with_for_update().populate_existing().one()
            )
            outcome = change(game_model.pending_deadline_proposal)
            game_model.pending_deadline_proposal = outcome.proposal
            if outcome.set_deadline:
                game_model.deadline = _naive_utc(outcome.deadline)
                game_model.reminded_deadline = None
            session.commit()
            return outcome

    def get_games_with_pending_deadline_proposals(self) -> List[GameModel]:
        """Every game with a deadline proposal currently in flight. For the
        scheduler's expiry sweep -- most games return here empty, most of the
        time."""
        with self.session_factory() as session:
            return (
                session.query(GameModel)
                .filter(GameModel.pending_deadline_proposal.isnot(None))
                .all()
            )

    def get_phase_code_at(self, game_id: int, when: datetime) -> Optional[str]:
        """The phase this game was in at ``when``, or None if undeterminable.

        Used to stamp ``messages.phase_code`` from the time a message was
        *composed* rather than the time it arrived -- the bot queues messages
        while the home server is unreachable, so the two can be different phases
        (see ``api.client_timestamp``).

        Derived from the snapshot trail: every processed turn writes a
        ``MapSnapshotModel`` whose ``phase_code`` is the phase that *began* then,
        so the phase in effect at ``when`` is the newest snapshot at or before it.
        With no snapshot that old, the message predates the first processed turn
        and belongs to the game's opening phase, which is what the caller passes
        as the current phase when this returns None for a fresh game.
        """
        if when.tzinfo is not None:
            when = when.astimezone(timezone.utc).replace(tzinfo=None)
        with self.session_factory() as session:
            snap = (
                session.query(MapSnapshotModel)
                .filter(MapSnapshotModel.game_id == game_id)
                .filter(MapSnapshotModel.created_at <= when)
                .order_by(MapSnapshotModel.created_at.desc(), MapSnapshotModel.id.desc())
                .first()
            )
            return str(snap.phase_code) if snap is not None else None

    def update_game_deadline(self, game_id: int, deadline: Optional[datetime]) -> None:
        """
        Update the deadline for a game.

        Args:
            game_id: The game ID to update
            deadline: The new deadline (or None to clear the deadline)

        ``games.deadline`` is a plain ``TIMESTAMP`` (no timezone) column: Postgres
        silently converts a tz-aware value to the connection's session timezone and
        stores it as naive wall-clock time on write. Every reader (the scheduler,
        ``get_deadline``) then reinterprets a naive value as UTC -- correct only if
        it was actually stored as UTC. A non-UTC session timezone (e.g. a local dev
        Postgres defaulting to the machine's zone) would otherwise silently shift
        every deadline by the zone offset. Normalize to naive UTC here so the
        round trip is correct regardless of session timezone configuration.
        """
        deadline = _naive_utc(deadline)
        with self.session_factory() as session:
            game = session.query(GameModel).filter_by(id=game_id).first()
            if game:
                game.deadline = deadline
                # A new deadline gets its own 10-minute reminder.
                game.reminded_deadline = None
                session.commit()

    def replace_game_deadline_if_unchanged(
        self,
        game_id: int,
        seen_deadline: datetime,
        seen_phase: Optional[str],
        deadline: Optional[datetime],
    ) -> bool:
        """Set the deadline to ``deadline`` only while the game is still in
        ``seen_phase`` with the deadline ``seen_deadline`` the caller read;
        ``True`` if it wrote.

        A single conditional UPDATE (like ``claim_deadline_reminder``), so a
        deadline another path wrote after the caller's read -- the one
        ``arm_scheduled_deadline`` sets when the last seat fills, or a new
        phase's -- is never overwritten. Clears ``reminded_deadline`` as every
        deadline write does.
        """
        with self.session_factory() as session:
            result = session.execute(
                text(
                    "UPDATE games SET deadline = :new, reminded_deadline = NULL "
                    "WHERE id = :id AND deadline = :seen AND phase_code = :phase"
                ),
                {
                    "new": _naive_utc(deadline),
                    "seen": _naive_utc(seen_deadline),
                    "phase": seen_phase,
                    "id": game_id,
                },
            )
            session.commit()
            return bool(result.rowcount == 1)  # type: ignore[attr-defined]

    def claim_deadline_reminder(self, game_id: int, deadline: datetime) -> bool:
        """Record that the 10-minute reminder for ``deadline`` is being sent;
        ``True`` only for the one caller that records it.

        A single conditional UPDATE, so of any number of scheduler ticks --
        across restarts and uvicorn workers -- exactly one wins per deadline
        value: it matches only while ``deadline`` is still the one the caller
        read and the reminder for it has not been claimed.
        """
        naive = _naive_utc(deadline)
        with self.session_factory() as session:
            result = session.execute(
                text(
                    "UPDATE games SET reminded_deadline = :d WHERE id = :id "
                    "AND deadline = :d AND reminded_deadline IS DISTINCT FROM :d"
                ),
                {"d": naive, "id": game_id},
            )
            session.commit()
            return bool(result.rowcount == 1)  # type: ignore[attr-defined]


    def claim_game_start_announcement(self, game_id: int) -> bool:
        """Claim the one start announcement of a game: ``True`` for exactly one
        caller, ever. A single conditional UPDATE, so two requests that fill the
        table at once (or a dummy and a join) cannot both win."""
        with self.session_factory() as session:
            result = session.execute(
                text(
                    "UPDATE games SET start_announced_at = :now "
                    "WHERE id = :id AND start_announced_at IS NULL"
                ),
                {"now": utcnow_naive(), "id": game_id},
            )
            session.commit()
            return bool(result.rowcount == 1)  # type: ignore[attr-defined]


    # --- Orders ---

    # --- Messages ---
    def create_message(
        self,
        game_id: int,
        sender_user_id: int,
        recipient_power: Optional[str],
        text: str,
        timestamp: Optional[datetime] = None,
        phase_code: Optional[str] = None,
        anonymous: bool = False,
    ):
        """Store a diplomatic message.

        ``timestamp`` is the moment the message was *composed*, when the caller
        knows it -- the bot passes the time a player typed the message, which
        can be much earlier than now if it sat in the bot's offline queue while
        the API was unreachable. Defaults to now. Must be naive UTC
        (see ``utcnow_naive``); an aware value is normalised here so no caller
        can store a shifted time.

        ``phase_code`` is the game phase the message was written in, so a game
        log can be read phase by phase. Callers resolve it from ``timestamp`` via
        ``get_phase_code_at``.

        ``anonymous`` marks a rumour: a broadcast whose sender is stored but
        never shown to anyone else.
        """
        if timestamp is None:
            timestamp = utcnow_naive()
        elif timestamp.tzinfo is not None:
            timestamp = timestamp.astimezone(timezone.utc).replace(tzinfo=None)
        with self.session_factory() as session:
            msg = MessageModel(
                game_id=game_id,
                sender_user_id=sender_user_id,
                recipient_power=recipient_power,
                text=text,
                timestamp=timestamp,
                phase_code=phase_code,
                anonymous=anonymous,
            )
            session.add(msg)
            session.commit()
            session.refresh(msg)
            return msg

    def get_messages_by_game_id(
        self,
        game_id: int,
        *,
        broadcasts_only: bool = False,
        viewer_power: Optional[str] = None,
        viewer_user_id: Optional[int] = None,
    ) -> List[MessageModel]:
        """A game's messages, oldest first, as a list loaded inside the session.

        With no filter, every message (the admin's archive export). With
        ``broadcasts_only``, only messages with no recipient. With a viewer
        (``viewer_power`` and/or ``viewer_user_id``), the broadcasts plus the
        private messages addressed to ``viewer_power`` or sent by
        ``viewer_user_id``.

        It must return a materialized list, never a lazy ``Query``: a query
        run after this ``with`` block closes autobegins the closed session on
        a fresh pooled connection that nothing returns, and enough of them
        exhaust the pool (DN1).
        """
        with self.session_factory() as session:
            query = session.query(MessageModel).filter(MessageModel.game_id == game_id)
            if broadcasts_only:
                query = query.filter(MessageModel.recipient_power.is_(None))
            elif viewer_power is not None or viewer_user_id is not None:
                visible = [MessageModel.recipient_power.is_(None)]
                if viewer_power is not None:
                    visible.append(MessageModel.recipient_power == viewer_power)
                if viewer_user_id is not None:
                    visible.append(MessageModel.sender_user_id == viewer_user_id)
                query = query.filter(or_(*visible))
            return query.order_by(MessageModel.timestamp.asc(), MessageModel.id.asc()).all()

    def delete_all_messages(self) -> None:
        with self.session_factory() as session:
            session.query(MessageModel).delete()
            session.commit()

    # --- Snapshots & History ---
    def create_game_snapshot(
        self,
        game_id: int,
        turn: int,
        year: int,
        season: str,
        phase: str,
        phase_code: str,
        game_state: Dict[str, Any],
        state_json: Optional[Dict[str, Any]] = None,
        replace: bool = True,
    ) -> MapSnapshotModel:
        """Record a point-in-time snapshot.

        ``game_state`` is the view shape (used for the ``units``/``supply_centers``
        columns, kept for ``/history`` and ``/replay``). ``state_json``, when given,
        is the raw serialized ``GameState`` (``engine.serialization.state_to_dict``)
        -- the only shape ``restore_game_snapshot`` can rebuild a ``Game`` from.

        A game has one row per turn (``uq_map_snapshots_game_turn``): a turn
        that already has one gets its board replaced (``replace=False``: is left
        as it is, and that row is returned), never a second row.
        """
        with self.session_factory() as session:
            snap_id = upsert_map_snapshot(
                session,
                game_id=game_id,
                turn_number=turn,
                phase_code=phase_code,
                units=game_state.get('units', {}),
                supply_centers=game_state.get('supply_centers', {}),
                state_json=state_json,
                replace=replace,
            )
            session.commit()
            snap = session.query(MapSnapshotModel).filter_by(id=snap_id).one()
            # dynamic attribute for compatibility
            setattr(snap, 'phase', phase)
            return snap

    def get_game_snapshot_by_game_id_and_turn(self, game_id: int, turn: int) -> Optional[MapSnapshotModel]:
        with self.session_factory() as session:
            return session.query(MapSnapshotModel).filter_by(game_id=game_id, turn_number=turn).first()

    def get_latest_game_snapshot_by_game_id_and_phase_code(self, game_id: int, phase_code: str) -> Optional[MapSnapshotModel]:
        with self.session_factory() as session:
            return session.query(MapSnapshotModel).filter_by(game_id=game_id, phase_code=phase_code).order_by(MapSnapshotModel.id.desc()).first()

    def update_game_snapshot_map_image_path(self, snapshot_id: int, map_path: str) -> None:
        with self.session_factory() as session:
            snap = session.query(MapSnapshotModel).filter_by(id=snapshot_id).first()
            if snap:
                snap.map_image_path = map_path
                session.commit()

    def get_game_snapshots_by_game_id(self, game_id: int) -> List[MapSnapshotModel]:
        """The game's ``map_snapshots`` rows, oldest turn first."""
        with self.session_factory() as session:
            return (
                session.query(MapSnapshotModel)
                .filter_by(game_id=game_id)
                .order_by(MapSnapshotModel.turn_number)
                .all()
            )

    def get_game_board_trail(self, game_id: int) -> List[Dict[str, Any]]:
        """The game's boards, oldest turn first, as plain dicts: each
        ``map_snapshots`` row's ``turn``, ``phase_code``, ``centers`` (power ->
        supply centres owned) and ``units`` (power -> units). No ORM rows leave."""
        with self.session_factory() as session:
            rows = (
                session.query(MapSnapshotModel)
                .filter_by(game_id=game_id)
                .order_by(MapSnapshotModel.turn_number)
                .all()
            )
            trail: List[Dict[str, Any]] = []
            for row in rows:
                centers: Dict[str, int] = {}
                for owner in (row.supply_centers or {}).values():
                    centers[owner] = centers.get(owner, 0) + 1
                units: Dict[str, int] = {}
                for unit in row.units or []:
                    units[unit["power"]] = units.get(unit["power"], 0) + 1
                trail.append({"turn": row.turn_number, "phase_code": row.phase_code, "centers": centers, "units": units})
            return trail

    def get_game_snapshot_by_id(self, id: int, game_id: Optional[int] = None) -> Optional[MapSnapshotModel]:
        with self.session_factory() as session:
            q = session.query(MapSnapshotModel).filter_by(id=id)
            if game_id is not None:
                q = q.filter_by(game_id=game_id)
            return q.first()

    def get_game_snapshots_with_old_map_images(self, cutoff_time: datetime) -> List[MapSnapshotModel]:
        """
        Get all game snapshots with map images older than the cutoff time.
        
        Args:
            cutoff_time: Datetime threshold - snapshots older than this will be returned
            
        Returns:
            List of MapSnapshotModel objects with map_image_path older than cutoff_time
        """
        with self.session_factory() as session:
            return session.query(MapSnapshotModel).filter(
                MapSnapshotModel.map_image_path.isnot(None),
                MapSnapshotModel.created_at < cutoff_time
            ).all()

    def delete_all_game_snapshots(self) -> None:
        with self.session_factory() as session:
            session.query(MapSnapshotModel).delete()
            session.commit()


    def delete_all_players(self) -> None:
        with self.session_factory() as session:
            session.query(PlayerModel).delete()
            session.commit()

    def delete_game(self, game_id: int) -> bool:
        """Delete one game and everything that hangs off it, in one transaction.

        The live schema does not match the models here: ``players`` and
        ``messages`` reference ``games`` with ``ON DELETE NO ACTION`` (the models
        say CASCADE; the migrations never did), so those are cleared explicitly;
        everything else (map snapshots, ...) cascades. Returns False
        if there was no such game.
        """
        with self.session_factory() as session:
            if session.query(GameModel.id).filter_by(id=game_id).first() is None:
                return False
            session.query(MessageModel).filter_by(game_id=game_id).delete()
            session.query(PlayerModel).filter_by(game_id=game_id).delete()
            session.query(GameModel).filter_by(id=game_id).delete()
            session.commit()
        return True

    def delete_all_games(self) -> None:
        with self.session_factory() as session:
            session.query(GameModel).delete()
            session.commit()

    # --- Bot outbox (server -> bot notifications) ---
    #
    # See ``BotOutboxModel``: every player DM is committed here and pulled by the
    # bot, so a bot or tunnel outage delays notifications instead of dropping them.

    # --- Feedback ---
    def create_feedback(
        self,
        *,
        user_id: Optional[int],
        source: str,
        text: str,
        game_id: Optional[str] = None,
        phase_code: Optional[str] = None,
    ) -> int:
        """Record one player report. Returns its id."""
        with self.session_factory() as session:
            row = FeedbackModel(
                user_id=user_id,
                source=source,
                text=text,
                game_id=game_id,
                phase_code=phase_code,
                created_at=utcnow_naive(),
            )
            session.add(row)
            session.commit()
            return int(row.id)

    def count_feedback_since(self, user_id: int, since: datetime) -> int:
        with self.session_factory() as session:
            return (
                session.query(FeedbackModel)
                .filter(FeedbackModel.user_id == user_id, FeedbackModel.created_at >= since)
                .count()
            )

    def list_feedback(self, limit: int = 100) -> List[Dict[str, Any]]:
        """The newest reports first, with the reporter's name and Telegram id."""
        with self.session_factory() as session:
            rows = (
                session.query(FeedbackModel, UserModel)
                .outerjoin(UserModel, UserModel.id == FeedbackModel.user_id)
                .order_by(FeedbackModel.id.desc())
                .limit(limit)
                .all()
            )
            return [
                {
                    "id": f.id,
                    "created_at": f.created_at.isoformat() if f.created_at else None,
                    "source": f.source,
                    "game_id": f.game_id,
                    "phase_code": f.phase_code,
                    "text": f.text,
                    "user_id": f.user_id,
                    "nickname": u.nickname if u is not None else None,
                    "telegram_id": u.telegram_id if u is not None else None,
                }
                for f, u in rows
            ]

    def enqueue_bot_notification(
        self,
        telegram_id: str | int,
        message: str,
        *,
        kind: str = "dm",
        payload: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Queue one notification for the bot to deliver. Returns the row id."""
        with self.session_factory() as session:
            row = BotOutboxModel(
                kind=kind,
                telegram_id=str(telegram_id),
                message=message,
                payload=payload,
                created_at=utcnow_naive(),
            )
            session.add(row)
            session.commit()
            row_id = int(row.id)
        # After the commit, so a woken long-poll can see the row.
        for listener in list(_bot_outbox_listeners):
            listener()
        return row_id

    def fetch_pending_bot_notifications(
        self, limit: int = 50, *, after_id: int = 0
    ) -> List[Dict[str, Any]]:
        """Undelivered notifications, oldest first.

        ``after_id`` lets a caller page past rows it already holds (and lets
        tests scope themselves to rows created after a checkpoint).
        """
        with self.session_factory() as session:
            rows = (
                session.query(BotOutboxModel)
                .filter(BotOutboxModel.delivered_at.is_(None))
                .filter(BotOutboxModel.id > int(after_id))
                .order_by(BotOutboxModel.id)
                .limit(max(1, min(int(limit), 500)))
                .all()
            )
            return [
                {
                    "id": int(r.id),
                    "kind": r.kind,
                    "telegram_id": r.telegram_id,
                    "message": r.message,
                    "payload": r.payload,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "attempts": int(r.attempts or 0),
                }
                for r in rows
            ]

    def max_bot_outbox_id(self) -> int:
        """Highest outbox id so far (0 when empty). A checkpoint for tests."""
        with self.session_factory() as session:
            value = session.query(sa_func.max(BotOutboxModel.id)).scalar()
            return int(value or 0)

    def ack_bot_notifications(
        self,
        delivered_ids: List[int],
        failed: Optional[Dict[int, str]] = None,
    ) -> int:
        """Mark rows delivered.

        ``failed`` maps id -> error for rows Telegram rejected *permanently*
        (user blocked the bot, chat not found). They are marked delivered too --
        retrying cannot help -- but keep ``last_error`` so the failure is
        auditable rather than silently absorbed. Transient failures are simply
        not acked and come back on the next pull. Returns rows updated.
        """
        failed = failed or {}
        ids = {int(i) for i in delivered_ids} | {int(i) for i in failed}
        if not ids:
            return 0
        now = utcnow_naive()
        with self.session_factory() as session:
            rows = (
                session.query(BotOutboxModel)
                .filter(BotOutboxModel.id.in_(ids))
                .filter(BotOutboxModel.delivered_at.is_(None))
                .all()
            )
            for row in rows:
                row.delivered_at = now
                row.attempts = int(row.attempts or 0) + 1
                error = failed.get(int(row.id))
                if error:
                    row.last_error = error[:2000]
            session.commit()
            return len(rows)

    def purge_delivered_bot_notifications(
        self, older_than_days: int = OUTBOX_DELIVERED_RETENTION_DAYS
    ) -> int:
        cutoff = utcnow_naive() - timedelta(days=older_than_days)
        with self.session_factory() as session:
            n = (
                session.query(BotOutboxModel)
                .filter(BotOutboxModel.delivered_at.isnot(None))
                .filter(BotOutboxModel.delivered_at < cutoff)
                .delete(synchronize_session=False)
            )
            session.commit()
            return int(n)

    # --- Idempotency keys (bot -> server retried writes) ---
    #
    # See ``IdempotencyKeyModel`` and ``server.api.idempotency``.

    def get_idempotent_response(self, key: str) -> Optional[Dict[str, Any]]:
        """The stored ``{status_code, response_json, endpoint}`` for ``key``, or
        None (also while the key is only reserved)."""
        with self.session_factory() as session:
            row = session.get(IdempotencyKeyModel, key)
            if row is None or int(row.status_code) == IDEMPOTENCY_PENDING_STATUS:
                return None
            return {
                "status_code": int(row.status_code),
                "response_json": row.response_json,
                "endpoint": row.endpoint,
            }

    def reserve_idempotency_key(self, key: str, endpoint: str) -> Optional[Dict[str, Any]]:
        """Claim ``key`` for a request about to run its route.

        Returns ``{"reserved": token}`` when this caller holds the key now: it
        was free, or its reservation was stale (older than
        ``IDEMPOTENCY_STALE_AFTER``) and this caller took it over. Otherwise
        returns what holds it: ``{"pending": True}`` while another request runs,
        or the stored response (``get_idempotent_response``'s shape). The insert
        rests on the primary key, so of two concurrent callers exactly one wins.

        ``token`` (the reservation's ``created_at``) names this caller's
        reservation: ``release_idempotency_key`` and ``store_idempotent_response``
        act only on a row still carrying it, so a request that ran past the
        stale limit cannot delete or fill the reservation of the one that took
        its key over.
        """
        from sqlalchemy.exc import IntegrityError
        now = utcnow_naive()
        with self.session_factory() as session:
            session.add(
                IdempotencyKeyModel(
                    key=key, endpoint=endpoint[:255], status_code=IDEMPOTENCY_PENDING_STATUS, created_at=now
                )
            )
            try:
                session.commit()
                return {"reserved": now}
            except IntegrityError:
                session.rollback()
            taken_over = (
                session.query(IdempotencyKeyModel)
                .filter(
                    IdempotencyKeyModel.key == key,
                    IdempotencyKeyModel.status_code == IDEMPOTENCY_PENDING_STATUS,
                    IdempotencyKeyModel.created_at < now - IDEMPOTENCY_STALE_AFTER,
                )
                .update({IdempotencyKeyModel.created_at: now}, synchronize_session=False)
            )
            session.commit()
            if taken_over:
                return {"reserved": now}
        stored = self.get_idempotent_response(key)
        return stored if stored is not None else {"pending": True}

    def release_idempotency_key(self, key: str, token: datetime) -> None:
        """Drop the reservation ``token`` names (its request stored nothing), so
        a retry runs the route afresh. A stored response, or a reservation
        another request has since taken over, is never removed."""
        with self.session_factory() as session:
            session.query(IdempotencyKeyModel).filter(
                IdempotencyKeyModel.key == key,
                IdempotencyKeyModel.status_code == IDEMPOTENCY_PENDING_STATUS,
                IdempotencyKeyModel.created_at == token,
            ).delete(synchronize_session=False)
            session.commit()

    def store_idempotent_response(
        self,
        key: str,
        endpoint: str,
        status_code: int,
        response_json: Any,
        token: Optional[datetime] = None,
    ) -> bool:
        """Store the first response for ``key``. With ``token`` (from
        ``reserve_idempotency_key``) it fills that reservation and stores
        nothing if the reservation is no longer this caller's; without one
        (the reservation could not be made) it inserts. Returns False when
        nothing was stored: a response is already there, or the key was taken
        over."""
        from sqlalchemy.exc import IntegrityError
        with self.session_factory() as session:
            if token is not None:
                filled = (
                    session.query(IdempotencyKeyModel)
                    .filter(
                        IdempotencyKeyModel.key == key,
                        IdempotencyKeyModel.status_code == IDEMPOTENCY_PENDING_STATUS,
                        IdempotencyKeyModel.created_at == token,
                    )
                    .update(
                        {
                            IdempotencyKeyModel.endpoint: endpoint[:255],
                            IdempotencyKeyModel.status_code: int(status_code),
                            IdempotencyKeyModel.response_json: response_json,
                            IdempotencyKeyModel.created_at: utcnow_naive(),
                        },
                        synchronize_session=False,
                    )
                )
                session.commit()
                return bool(filled)
            session.add(
                IdempotencyKeyModel(
                    key=key,
                    endpoint=endpoint[:255],
                    status_code=int(status_code),
                    response_json=response_json,
                    created_at=utcnow_naive(),
                )
            )
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return False
            return True

    def purge_idempotency_keys(self, older_than_days: int = IDEMPOTENCY_RETENTION_DAYS) -> int:
        cutoff = utcnow_naive() - timedelta(days=older_than_days)
        with self.session_factory() as session:
            n = (
                session.query(IdempotencyKeyModel)
                .filter(IdempotencyKeyModel.created_at < cutoff)
                .delete(synchronize_session=False)
            )
            session.commit()
            return int(n)

    # --- Misc helpers --- 
    def execute_query(self, sql: str) -> None:
        """Execute a raw SQL query. Used for health checks."""
        with self.session_factory() as session:
            session.execute(text(sql))
            session.commit()

    def commit(self) -> None:
        # Sessions are scoped per method; no global commit required
        return None

    def refresh(self, obj: Any) -> None:
        # Not meaningful with per-method sessions
        return None
