"""The DAIDE TCP listener (Track D, D4) -- replaces `server.daide_protocol`.

`DaideServer` is an `asyncio.start_server`-based listener, one instance per
game: it owns the game a session's `NME`/`IAM` resolves against, the registry
of which power a live `DaideSession` occupies, the reusable per-power
passcodes (so `IAM` can reclaim a slot after a dropped connection or an API
restart: their verifiers are stored on the game row, EK3), and the
cross-session broadcasts (`notify_game_processed`, draw completion, admin
chat, press relay).

Everything here runs on one asyncio event loop (the process's own), so the
registry dicts below need no locking beyond "don't `await` in the middle of a
mutation" -- which none of the mutating methods do.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import socket
import time
from datetime import datetime, timezone
from collections.abc import Callable
from typing import Any, Optional

from sqlalchemy.exc import SQLAlchemyError

from engine.serialization import resolution_from_dict
from engine.types import STANDARD_POWERS
from server.daide import clauses
from server.daide import session as session_mod
from server.daide import tokens as t
from server.daide.session import DaideSession
from server.daide.tokens import Token

__all__ = ["DaideServer"]

_logger = logging.getLogger("diplomacy.server.daide")

DEFAULT_PORT = 8432

# TCP keepalive on every accepted connection: a seated client whose network
# vanishes without a FIN or RST is noticed after about KEEPIDLE + KEEPCNT *
# KEEPINTVL seconds (three minutes), its session ends, and its power can be
# reclaimed with `IAM` from a new connection.
KEEPALIVE_IDLE_SECONDS = 60
KEEPALIVE_INTERVAL_SECONDS = 20
KEEPALIVE_PROBES = 6

# Passcodes are drawn with `secrets` from the positive DAIDE integer range
# (1..8191). The space is small, so a failed `IAM` also ends its connection
# (`DaideSession._cmd_iam`): each guess costs a new connection and handshake.
MAX_PASSCODE = 8191
# After a wrong `IAM` passcode for a power, every `IAM` for that power is
# refused, right passcode or not, so guesses cannot be made faster than one
# per lockout. The lockout starts at this many seconds and doubles with each
# consecutive wrong passcode (5 s, 10 s, 20 s ...) up to the cap; a right
# `IAM` resets it. A sweep of 8191 guesses therefore takes far longer than a game.
IAM_LOCKOUT_SECONDS: float = 5.0
IAM_LOCKOUT_MAX_SECONDS: float = 3600.0
# Concurrent connections one peer address may hold open on the listener.
MAX_CONNECTIONS_PER_IP = 8


def enable_keepalive(sock: socket.socket) -> None:
    """Turn on TCP keepalive for ``sock``, with the timings above where the
    platform lets them be set (``TCP_KEEPIDLE`` and friends are not on every OS)."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (
        ("TCP_KEEPIDLE", KEEPALIVE_IDLE_SECONDS),
        ("TCP_KEEPINTVL", KEEPALIVE_INTERVAL_SECONDS),
        ("TCP_KEEPCNT", KEEPALIVE_PROBES),
    ):
        if hasattr(socket, name):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)


class DaideServer:
    """Owns the listening socket, the game it serves, and the connection registry.

    ``game_service`` is the sole entry point into the engine (per
    `CLAUDE.md`'s "non-engine code goes through GameService" rule).
    ``db_service`` is optional and used *only* by `deadline_seconds` to mirror
    the existing ``GET /games/{id}/deadline`` route's read path -- no new
    persistence accessor is added for this.

    ``on_draw_vote`` is called as ``on_draw_vote(game_id, power, vote, result)``
    after every recorded `DRW` / `NOT (DRW)`, with ``result`` the dict
    `GameService.submit_draw_vote` returned. `_api_module` passes
    `api.shared.after_draw_vote`, so a DAIDE vote notifies the Telegram players
    exactly as an HTTP one does; the hook keeps this package from importing
    `server.api`.

    ``on_orders_changed`` is called as ``on_orders_changed(game_id)`` after every
    `SUB` / `NOT (SUB)` changed a power's pending orders, and after `GOF` /
    `NOT (GOF)` changed its wait flag. `_api_module` passes a callback that runs
    ``invalidate_cache("games/{id}")``, as the HTTP order routes do, so the
    cached ``GET /games/{id}/state`` is not served stale.

    ``on_draw_ended`` is called as ``on_draw_ended(game_id, winners)`` when the
    listener itself ended the game as a draw, with no vote cast (a released
    power leaving a quorum whose votes are all in, EK4). `_api_module` passes
    `api.shared.after_draw_ended`, which settles and announces it as every
    other draw is (cache, deadline, players, group).

    ``on_turn_ready`` is called as ``on_turn_ready(game_id)`` on a worker thread
    (`asyncio.to_thread`) after a `SUB` or `GOF` that may have made the turn
    ready (EK2). `_api_module` passes `api.shared.maybe_auto_process`, which
    processes the turn when every power a DAIDE client holds has a complete
    set of orders and none has sent `NOT (GOF)`, and pushes the turn back to
    the sessions through `notify_game_processed`.

    ``passcode_key`` keys the HMAC-SHA256 that turns a passcode into the
    verifier stored on the game row (``games.daide_passcodes``): the database
    never holds a passcode, and with only 8191 of them an unkeyed hash would be
    no better. A random per-instance key when not given; `_api_module` passes
    the host's ``DIPLOMACY_JWT_SECRET``, so the verifiers outlive a restart.

    ``resume=True`` (what `_api_module` passes) makes `start()` re-attach to
    the newest DAIDE game when it is still active, with the passcodes issued
    for it, so the API restarting does not orphan a bot-only game (EK3).
    """

    def __init__(
        self,
        game_service: Any,
        db_service: Optional[Any] = None,
        # nosec B104 -- deliberate: the DAIDE listener must accept external client
        # connections in production; binding loopback would break the protocol.
        host: str = "0.0.0.0",  # nosec B104
        port: int = DEFAULT_PORT,
        game_id: Optional[str] = None,
        on_draw_vote: Optional[Callable[[str, str, bool, dict[str, Any]], None]] = None,
        on_orders_changed: Optional[Callable[[str], None]] = None,
        on_turn_ready: Optional[Callable[[str], Any]] = None,
        on_draw_ended: Optional[Callable[[str, list[str]], None]] = None,
        passcode_key: Optional[bytes] = None,
        resume: bool = False,
    ) -> None:
        self.game_service = game_service
        self.on_draw_vote = on_draw_vote
        self.on_orders_changed = on_orders_changed
        self.on_turn_ready = on_turn_ready
        self.on_draw_ended = on_draw_ended
        self.map = game_service.map
        self.db_service = db_service
        self.host = host
        self.port = port
        self._game_id = game_id
        if not passcode_key and resume:
            _logger.error(
                "DAIDE: no passcode key (DIPLOMACY_JWT_SECRET is empty); passcodes "
                "issued now cannot be reclaimed after a restart"
            )
        self._passcode_key = passcode_key if passcode_key else secrets.token_bytes(32)
        self._resume = resume and game_id is None
        self._server: Optional[asyncio.base_events.Server] = None

        # game_id -> power -> live session
        self._sessions: dict[str, dict[str, DaideSession]] = {}
        # game_id -> power -> passcode verifier (`_verifier`), kept across
        # disconnects for IAM reclaim and mirrored on the game row (EK3)
        self._passcodes: dict[str, dict[str, str]] = {}
        # game_id -> power -> time.monotonic() before which IAM is refused
        self._iam_locked_until: dict[str, dict[str, float]] = {}
        # game_id -> power -> consecutive wrong IAM passcodes (sets the lockout)
        self._iam_failures: dict[str, dict[str, int]] = {}
        # peer address -> open connections; ``_now`` is the clock (tests replace it)
        self._connections_by_ip: dict[str, int] = {}
        self._now: Callable[[], float] = time.monotonic
        # game_id -> powers already reported eliminated (diffed each notify)
        self._eliminated_seen: dict[str, frozenset[str]] = {}
        # game_id -> has a completion (DRW or SLO) already been broadcast.
        # Kept after the game ends (one entry per finished game), so a late
        # second completion broadcast for it (BD10) stays a no-op.
        self._completion_notified: dict[str, bool] = {}
        # game_id -> power -> (client name, client version) from its NME, for SMR
        self._clients: dict[str, dict[str, tuple[str, str]]] = {}
        # game_id -> power -> the year its OUT was sent, for SMR
        self._elimination_years: dict[str, dict[str, int]] = {}

    @property
    def game_id(self) -> str:
        """The game this server serves. Raises if none has been created yet --
        use `current_game_id` for a non-raising check, or `ensure_game_id()`
        to create one on demand."""
        if self._game_id is None:
            raise RuntimeError(
                "no game has been created yet -- DaideServer defers game "
                "creation to the first successful NME (ensure_game_id()), "
                "not to start() or accepting a connection; see start()'s "
                "docstring for why"
            )
        return self._game_id

    @property
    def current_game_id(self) -> Optional[str]:
        """Non-raising peek at `game_id` -- `None` until `ensure_game_id()`
        has actually run (or a game_id was supplied at construction)."""
        return self._game_id

    def ensure_game_id(self) -> str:
        """Create this server's game on first real use, if it doesn't exist
        yet. Idempotent -- a second call returns the same id, no second game.

        Called from `session.py`'s `NME` handler, deliberately not from
        `start()` or `_handle_client()` -- see `start()`'s docstring for why
        eager creation there is actively harmful for this repo.

        A game that has ended meanwhile (an admin processed it to a solo with no
        session connected, say) is dropped first, so the `NME` starts a new
        one (EK2)."""
        if self._game_id is not None and (self.game_service.meta(self._game_id) or {}).get("status") != "active":
            self._forget_game(self._game_id)
        if self._game_id is None:
            # Marked as DAIDE's: its seats live in this object, not in seat
            # rows, so the full-table rule must not wait on them. Processed
            # as soon as every held power is ready (EK2): there is no admin.
            self._game_id = self.game_service.create_game(daide=True, auto_process=True)
        return self._game_id

    async def end_game_if_over(self) -> None:
        """Before an `NME`: if the listener's game is no longer active (it ended
        and the end has not reached the sessions yet, or ended with nobody
        connected), end it here -- `SCO`, `NOW`, `SLO`/`DRW`, `SMR` and `OFF` to
        every session still on it, connections closed -- so the `NME` starts a
        new game and no seated bot is left on the old one unheard. A game whose
        status is not active but which has not completed gets just `OFF`."""
        game_id = self._game_id
        if game_id is None or (self.game_service.meta(game_id) or {}).get("status") == "active":
            return
        await self.notify_game_processed(game_id)
        if self._game_id == game_id:
            await self._end_game(game_id, None)

    # -- lifecycle ------------------------------------------------------------

    def resume_game(self) -> Optional[str]:
        """Re-attach to the newest DAIDE game if it is still active (EK3): its
        id becomes this listener's game, and the passcode verifiers stored for
        it become the held powers, so each client's `IAM` with its old passcode
        reclaims its power, and the powers held before the restart keep holding
        up the turn (`unheld_powers`) until released. An ended game is not
        resumed: the next `NME` starts a new one. Only reads; returns the id."""
        found = self.game_service.latest_daide_game()
        if found is None:
            return None
        game_id, verifiers = found
        game = self.game_service.load(game_id)
        self._game_id = game_id
        self._passcodes[game_id] = dict(verifiers)
        if game is not None:  # already reported before the restart: no second OUT
            self._eliminated_seen[game_id] = game.eliminated_powers()
        _logger.info("DAIDE: resumed game %s (%d powers held)", game_id, len(verifiers))
        return game_id

    async def start(self) -> None:
        """Bind the listening socket. Never creates a game; with ``resume``
        it first re-attaches to a still-active DAIDE game (`resume_game`, a
        read).

        Game creation is deliberately deferred to the first successful `NME`
        (`ensure_game_id()`), not done here, because `CLAUDE.md` documents
        that this repo auto-deploys to production on every merge to `main`
        that passes CI (`systemctl restart diplomacy-api`) -- if `start()`
        created a game whenever ``game_id`` wasn't supplied (as it used to),
        every single deploy would mint one permanent orphan game row, whether
        or not a DAIDE client ever connects, and whether or not the socket
        even binds. Creating on first `NME` instead means a listener that
        nobody ever talks to costs nothing.

        ``asyncio.start_server`` wraps a coroutine ``client_connected_cb`` in
        its own `asyncio.Task` per connection automatically -- no extra
        bookkeeping needed here for "one task per session".
        """
        if self._resume:
            # A game that no longer loads, or a database that is briefly away,
            # must not keep the listener off on every restart: start fresh.
            try:
                self.resume_game()
            except (SQLAlchemyError, KeyError, ValueError, TypeError):
                _logger.exception("DAIDE: could not resume the last game; starting without it")
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        if self._server.sockets:
            self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Notify every open session (`OFF`), then close the listener and
        every connection still open, power or not.

        `Server.wait_closed` waits for every connection's handler to finish
        (Python 3.12+), so a peer that never hangs up (one idling before its
        `NME`, say) would block shutdown forever unless its transport is
        closed here: `close_clients` does that, and each session then ends on
        the resulting EOF.
        """
        for sessions in list(self._sessions.values()):
            for daide_session in list(sessions.values()):
                await daide_session.send_off()
        if self._server is not None:
            self._server.close()
            self._server.close_clients()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # No game-creation guard here either (see `start()`'s docstring) --
        # a connection that never sends a successful `NME` never mints a
        # game; `DaideSession` tolerates `current_game_id` being `None` until
        # then.
        peer = writer.get_extra_info("peername")
        ip = str(peer[0]) if peer else ""
        if self._connections_by_ip.get(ip, 0) >= MAX_CONNECTIONS_PER_IP:
            _logger.warning("DAIDE: refusing a connection from %s: %d already open", ip, MAX_CONNECTIONS_PER_IP)
            writer.close()
            return
        self._connections_by_ip[ip] = self._connections_by_ip.get(ip, 0) + 1
        try:
            sock = writer.get_extra_info("socket")
            if sock is not None:
                enable_keepalive(sock)
            daide_session = DaideSession(reader, writer, self)
            await daide_session.run()
        finally:
            left = self._connections_by_ip.get(ip, 1) - 1
            if left > 0:
                self._connections_by_ip[ip] = left
            else:
                self._connections_by_ip.pop(ip, None)

    # -- registry ---------------------------------------------------------

    def assign_power(self, game_id: str) -> Optional[str]:
        """The next unclaimed standard power (canonical `STANDARD_POWERS` order),
        or ``None`` if all seven are claimed.

        A power is claimed while a live session holds it *or* once a passcode
        has been issued for it: a seated client whose connection dropped keeps
        its power, and only `IAM` with that passcode (`try_reclaim`) takes it
        back. `release` frees a power for good."""
        claimed = set(self._sessions.get(game_id, {})) | set(self._passcodes.get(game_id, {}))
        for power in STANDARD_POWERS:
            if power not in claimed:
                return power
        return None

    def _verifier(self, game_id: str, power: str, passcode: int) -> str:
        """What is stored for a passcode: HMAC-SHA256 under ``passcode_key`` of
        the game, power and passcode."""
        message = f"{game_id}:{power}:{passcode}".encode()
        return hmac.new(self._passcode_key, message, hashlib.sha256).hexdigest()

    def register(self, game_id: str, power: str, daide_session: DaideSession) -> int:
        """Claim ``power`` (an unclaimed one, `assign_power`) for
        ``daide_session`` and return the fresh passcode issued for it. Its
        verifier is stored on the game row, for `IAM` after a restart (EK3)."""
        self._sessions.setdefault(game_id, {})[power] = daide_session
        self._clients.setdefault(game_id, {})[power] = (
            getattr(daide_session, "client_name", ""),
            getattr(daide_session, "client_version", ""),
        )
        passcode = secrets.randbelow(MAX_PASSCODE) + 1
        verifier = self._verifier(game_id, power, passcode)
        self._passcodes.setdefault(game_id, {})[power] = verifier
        self.game_service.set_daide_passcode(game_id, power, verifier)
        return passcode

    def try_reclaim(self, game_id: str, power: str, passcode: int, daide_session: DaideSession) -> bool:
        """`IAM (power) (passcode)` on a new connection: reclaim ``power``'s
        slot if the passcode matches what `register` issued and no other live
        session currently holds it.

        A wrong passcode locks ``power``: until then every `IAM` for it fails,
        the right passcode included. The lockout is `IAM_LOCKOUT_SECONDS` after
        the first wrong passcode and doubles with each consecutive one, up to
        `IAM_LOCKOUT_MAX_SECONDS`; a right `IAM` resets it. An attempt during
        the lockout neither extends it nor counts as a failure."""
        now = self._now()
        locked_until = self._iam_locked_until.setdefault(game_id, {})
        if now < locked_until.get(power, 0.0):
            return False
        stored = self._passcodes.get(game_id, {}).get(power)
        failures = self._iam_failures.setdefault(game_id, {})
        if stored is None or not hmac.compare_digest(stored, self._verifier(game_id, power, passcode)):
            count = failures.get(power, 0)
            failures[power] = count + 1
            locked_until[power] = now + min(IAM_LOCKOUT_SECONDS * 2 ** min(count, 30), IAM_LOCKOUT_MAX_SECONDS)
            return False
        failures.pop(power, None)
        sessions = self._sessions.setdefault(game_id, {})
        if power in sessions:
            return False  # slot is live under another connection right now
        sessions[power] = daide_session
        return True

    async def release(self, game_id: Optional[str], power: Optional[str], daide_session: DaideSession) -> None:
        """Give ``power`` up for good: unregister ``daide_session`` and forget
        the passcode, so the next `NME` may take it. For `REJ (MAP ...)`, and
        for a session that ends before its client got the passcode (`HLO`).
        Does nothing if another session holds the power.

        The power's wait flag and draw vote go with it (`GameService.release_seat`,
        as for a vacated HTTP seat): its client could raise the flag with
        `NOT (GOF)` before `HLO`, and nobody could lower it afterwards.

        The released power leaves the draw quorum (EK4): if the votes already
        cast are now the whole quorum, the game ends as a draw here: the
        ``on_draw_ended`` hook settles and announces it, and the sessions still
        on it get `DRW`, `SMR` and `OFF`."""
        if game_id is None or power is None:
            return
        sessions = self._sessions.get(game_id, {})
        holder = sessions.get(power)
        if holder is not None and holder is not daide_session:
            return
        sessions.pop(power, None)
        if self._passcodes.get(game_id, {}).pop(power, None) is not None:
            self.game_service.set_daide_passcode(game_id, power, None)
        if game_id == self._game_id:
            self.game_service.release_seat(game_id, power)
            winners = self.game_service.end_draw_if_agreed(game_id, absent=self.absent_powers(game_id))
            if winners is not None:
                if self.on_draw_ended is not None:
                    self.on_draw_ended(game_id, winners)
                await self.broadcast_draw_completion(game_id)

    def unregister(self, game_id: Optional[str], power: Optional[str], daide_session: DaideSession) -> None:
        if game_id is None or power is None:
            return
        sessions = self._sessions.get(game_id)
        if sessions and sessions.get(power) is daide_session:
            del sessions[power]

    def sessions_for(self, game_id: str) -> dict[str, DaideSession]:
        return dict(self._sessions.get(game_id, {}))

    def unheld_powers(self, game_id: str) -> frozenset[str]:
        """The powers no DAIDE client holds: never claimed, or released. A
        seated client whose connection dropped still holds its power (it may
        reclaim it with `IAM`). These play by civil disorder; the turn does not
        wait for them (EK2).

        Called from a worker thread (`api.shared.maybe_auto_process`): `dict.copy`
        is a single step under the GIL, so it never sees the dict mid-change."""
        held = self._passcodes.get(game_id, {}).copy()
        return frozenset(STANDARD_POWERS) - frozenset(held)

    def absent_powers(self, game_id: Optional[str]) -> frozenset[str]:
        """The powers the turn and the draw quorum leave out (EK2, EK4): in
        the listener's own game (created by `NME`, marked ``daide``), the
        unheld powers; empty for any other game. A game whose seats are
        Telegram players (a listener built with an existing ``game_id``) keeps
        them all: those powers have players who are not DAIDE clients."""
        if game_id is None or game_id != self._game_id:
            return frozenset()
        if not (self.game_service.meta(game_id) or {}).get("daide"):
            return frozenset()
        return self.unheld_powers(game_id)

    def _forget_game(self, game_id: str) -> None:
        """Drop everything kept for ``game_id`` but its completion flag; if it is
        the listener's game, the next `NME` creates a new one."""
        for registry in (self._sessions, self._passcodes, self._iam_locked_until, self._iam_failures,
                         self._eliminated_seen,
                         self._clients, self._elimination_years):
            registry.pop(game_id, None)
        if self._game_id == game_id:
            self._game_id = None

    def deadline_seconds(self, game_id: str) -> Optional[int]:
        """Seconds remaining until this game's stored deadline, or ``None`` if
        no deadline is set / no `db_service` was supplied. Mirrors the read
        path `GET /games/{id}/deadline` already uses -- no new accessor."""
        if self.db_service is None:
            return None
        row = self.db_service.get_game_by_game_id(game_id)
        deadline = getattr(row, "deadline", None) if row is not None else None
        if deadline is None:
            return None
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        return max(0, int(remaining))

    # -- broadcasts -----------------------------------------------------------

    def orders_changed(self, game_id: str) -> None:
        """A session submitted or cleared orders, or changed its wait flag: run
        the ``on_orders_changed`` hook."""
        if self.on_orders_changed is not None:
            self.on_orders_changed(game_id)

    async def turn_may_be_ready(self, game_id: str) -> None:
        """A `SUB` or `GOF` may have completed the turn: run the
        ``on_turn_ready`` hook on a worker thread (it reads and writes the
        database). A failure there is logged, not raised: the client's request
        was already answered, and its session must go on."""
        if self.on_turn_ready is None:
            return
        try:
            await asyncio.to_thread(self.on_turn_ready, game_id)
        except Exception:  # noqa: BLE001 -- boundary: a failed processing attempt must not end the client's session
            _logger.exception("DAIDE: auto-processing game %s failed", game_id)

    async def draw_voted(self, game_id: str, power: str, vote: bool, result: dict[str, Any]) -> None:
        """A session recorded a draw vote: run the ``on_draw_vote`` hook (the
        Telegram side), then, if the vote completed the draw, tell every DAIDE
        session (`DRW`)."""
        if self.on_draw_vote is not None:
            self.on_draw_vote(game_id, power, vote, result)
        if result.get("quorum_reached"):
            await self.broadcast_draw_completion(game_id)

    async def broadcast_draw_completion(self, game_id: str) -> None:
        """A `DRW` vote reached quorum: every session on this game gets the
        bare `DRW` completion notification (never `SLO` -- a real solo is only
        ever detected via `notify_game_processed`, see that method's docstring).

        Sent once per game: both `draw_voted` (a DAIDE vote) and the
        ``on_draw_vote`` hook (`api.shared.after_draw_vote`, which every vote
        reaches, BD10) call this for the same draw."""
        if self._completion_notified.get(game_id):
            return
        self._completion_notified[game_id] = True
        game = self.game_service.load(game_id)
        for daide_session in self.sessions_for(game_id).values():
            await daide_session.deliver([t.DRW])
        await self._end_game(game_id, game)

    async def _end_game(self, game_id: str, game: Any) -> None:
        """The game is over: send every session `SMR` (when the board could be
        read) and `OFF`, close the connections, and forget the game, so the
        next `NME` starts a new one (EK2)."""
        smr = self._smr_tokens(game_id, game) if game is not None else None
        for daide_session in self.sessions_for(game_id).values():
            if await daide_session.deliver(*([smr] if smr else []), [t.OFF]):
                daide_session.close_after_flush()
        self._forget_game(game_id)

    def _smr_tokens(self, game_id: str, game: Any) -> list[Token]:
        """``SMR (turn) (power ('name') ('version') centres [year]) ...``: the
        end-of-game summary, every power in token order. ``name``/``version``
        are what the client holding the power sent in `NME`, empty for a power
        no client ever held. The elimination year is the year its `OUT` was
        sent (the game's current year if it never was), given only for a
        power with no centres, as the pre-rewrite engine does."""
        state = game.state
        clients = self._clients.get(game_id, {})
        years = self._elimination_years.get(game_id, {})
        centres: dict[str, int] = {}
        for owner in state.ownership.values():
            centres[owner] = centres.get(owner, 0) + 1
        out: list[Token] = [t.SMR, *clauses.turn_clause(state.season, state.phase_type, state.year)]
        for power in STANDARD_POWERS:
            name, version = clients.get(power, ("", ""))
            group = [
                t.POWER_TOKEN_BY_ENGINE_NAME[power],
                *session_mod.text_clause(name),
                *session_mod.text_clause(version),
                Token.from_int(centres.get(power, 0)),
            ]
            if not centres.get(power):
                group.append(Token.from_int(years.get(power, state.year)))
            out += [t.OPEN_PAREN, *group, t.CLOSE_PAREN]
        return out

    async def broadcast_admin(
        self, game_id: str, from_name: str, message_tokens: list[Token], exclude: Optional[DaideSession] = None
    ) -> None:
        """Relay an `ADM (name) (message)` to every other session on the game
        (echo, no persistence -- there is no admin-chat table in this codebase)."""
        name_clause = session_mod.text_clause(from_name)
        for daide_session in self.sessions_for(game_id).values():
            if daide_session is exclude:
                continue
            await daide_session.deliver([t.ADM, *name_clause, t.OPEN_PAREN, *message_tokens, t.CLOSE_PAREN])

    async def relay_press(
        self, game_id: str, from_power: str, to_powers: list[str], message_tokens: list[Token]
    ) -> None:
        """Wrap a syntax-checked, opaque press payload in `FRM` and deliver it
        to each recipient's live session. A recipient with no session simply
        doesn't get it -- no offline mailbox (Track D Ground Rules)."""
        from_token = t.POWER_TOKEN_BY_ENGINE_NAME[from_power]
        to_tokens = [t.POWER_TOKEN_BY_ENGINE_NAME[p] for p in to_powers]
        sessions = self.sessions_for(game_id)
        for power in to_powers:
            daide_session = sessions.get(power)
            if daide_session is None:
                continue
            await daide_session.deliver(
                [
                    t.FRM,
                    t.OPEN_PAREN,
                    from_token,
                    t.CLOSE_PAREN,
                    t.OPEN_PAREN,
                    *to_tokens,
                    t.CLOSE_PAREN,
                    t.OPEN_PAREN,
                    *message_tokens,
                    t.CLOSE_PAREN,
                ]
            )

    async def notify_game_processed(
        self,
        game_id: str,
        *,
        resolved_phase: Optional[str] = None,
        resolution: Optional[dict[str, Any]] = None,
    ) -> None:
        """Push post-turn notifications to every session on ``game_id``.

        Sends, in this order: the `ORD`s, `SCO`, `NOW`, then any `OUT` and the
        completion message. Always sends `SCO` and `NOW`. Sends `ORD` (one message per adjudicated order)
        only when ``resolved_phase`` (the phase code -- e.g. ``"S1901M"`` --
        that was *just* adjudicated, captured by the caller before it called
        `GameService.process_turn`) is supplied: `game.state` has already
        advanced past that phase by the time this runs, so without it there is
        no reliable way to know which season/year/phase-type to tag the `ORD`
        turn clause with, and this deliberately doesn't guess. Sends `OUT` for
        any power `Game.eliminated_powers()` newly reports. Sends `SLO` if the
        game just completed via a solo (`Game.winner()` returns a single
        power) and a `DRW` completion wasn't already broadcast for it --
        `Game.draw()` is only ever reached through `submit_draw_vote`, which
        calls `broadcast_draw_completion` itself and marks
        ``_completion_notified`` immediately, so a `COMPLETED` status reaching
        this method un-notified is a solo (`SLO`) or a game that ended with no
        winner (BL6; `DRW`, as `DaideServer.broadcast_draw_completion` sends it).
        Either is followed by `SMR` and `OFF`, and the listener forgets the game
        (`_end_game`, EK2). Runs even with no session connected when
        ``game_id`` is the listener's game, so a game that ended unheard is
        still forgotten.

        ``resolution`` is that phase's serialized resolution, read by the caller
        when it processed the phase; without it the stored ``last_resolution``
        is used, which a later phase processed meanwhile (BV2) has replaced.
        """
        sessions = self.sessions_for(game_id)
        if not sessions and game_id != self._game_id:
            return
        game = self.game_service.load(game_id)
        if game is None:
            return

        now_tokens = session_mod.build_now_tokens(game.state, self.map)

        ord_messages: list[list[Token]] = []
        if resolved_phase is not None:
            resolution_dict = resolution if resolution is not None else self.game_service.last_resolution(game_id)
            if resolution_dict:
                resolution = resolution_from_dict(resolution_dict)
                try:
                    season, phase_type, year = session_mod.parse_phase_code(resolved_phase)
                except ValueError:
                    season = phase_type = year = None  # type: ignore[assignment]
                if phase_type is not None:
                    turn_tokens = list(clauses.turn_clause(season, phase_type, year))
                    ord_messages = session_mod.build_ord_messages(
                        resolution, resolution_dict.get("units"), phase_type, self.map, turn_tokens
                    )

        eliminated_now = game.eliminated_powers()
        eliminated_before = self._eliminated_seen.get(game_id, frozenset())
        newly_eliminated = sorted(eliminated_now - eliminated_before)
        self._eliminated_seen[game_id] = eliminated_now
        years = self._elimination_years.setdefault(game_id, {})
        for power in newly_eliminated:
            years.setdefault(power, game.state.year)

        completed = game.state.status.value == "COMPLETED"
        already_notified = self._completion_notified.get(game_id, False)
        winner = game.winner() if completed and not already_notified else None
        # BL7: completed, not yet announced, and no solo winner: the game ended
        # with nobody winning (BL6, or the last powers conceding together).
        no_winner = completed and not already_notified and winner is None

        # DAIDE order (and the pre-rewrite engine's `on_processed_notification`):
        # the resolved turn's ORDs, then SCO, then NOW. Bots such as DumbBot
        # update centre ownership only from SCO and start planning on NOW, so
        # SCO must arrive first and NOW last of the turn's board messages.
        sco_tokens = session_mod.build_sco_tokens(dict(game.state.ownership), self.map)
        messages: list[list[Token]] = [*ord_messages, sco_tokens, now_tokens]
        for power in newly_eliminated:
            messages.append([t.OUT, t.OPEN_PAREN, t.POWER_TOKEN_BY_ENGINE_NAME[power], t.CLOSE_PAREN])
        if winner is not None:
            messages.append([t.SLO, t.OPEN_PAREN, t.POWER_TOKEN_BY_ENGINE_NAME[winner], t.CLOSE_PAREN])
        if no_winner:
            messages.append([t.DRW])
        for daide_session in sessions.values():
            await daide_session.deliver(*messages)
        if completed and not already_notified:
            self._completion_notified[game_id] = True
            await self._end_game(game_id, game)
