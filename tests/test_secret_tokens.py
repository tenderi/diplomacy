"""Reset tokens and Telegram link codes (EU-L3).

Only ``sha256`` of either secret is stored, so a database or backup leak yields no
usable link. Each is consumed by one ``DELETE … RETURNING``: a second use, even a
concurrent one, fails. A user has one live reset token and one live link code;
issuing a new one, or using a reset token, ends the older ones.
"""
import hashlib
import itertools
import threading
import time
from typing import Callable, List, Optional

import pytest
from sqlalchemy import text

from persistence.database_service import DatabaseService
from tests.conftest import _get_db_url

pytestmark = [pytest.mark.database, pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")]

_seq = itertools.count()


@pytest.fixture
def service() -> DatabaseService:
    return DatabaseService(_get_db_url())


def _user(service: DatabaseService) -> int:
    email = f"eul3_{int(time.time() * 1000)}_{next(_seq)}@example.com"
    return int(service.create_user_with_password(email, "x").id)


def _stored(service: DatabaseService, sql: str, user_id: int) -> List[str]:
    with service.session_factory() as session:
        return [row[0] for row in session.execute(text(sql), {"u": user_id})]


def _sha(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def test_the_database_holds_only_the_hash_of_a_reset_token(service: DatabaseService) -> None:
    user_id = _user(service)
    token = service.create_password_reset_token(user_id)
    stored = _stored(service, "SELECT token FROM password_reset_tokens WHERE user_id = :u", user_id)
    assert stored == [_sha(token)]
    assert token not in stored


def test_the_database_holds_only_the_hash_of_a_link_code(service: DatabaseService) -> None:
    user_id = _user(service)
    code, _ = service.create_link_code(user_id)
    assert _stored(service, "SELECT code FROM link_codes WHERE user_id = :u", user_id) == [_sha(code)]


def test_a_reset_token_works_once(service: DatabaseService) -> None:
    user_id = _user(service)
    token = service.create_password_reset_token(user_id)
    assert service.consume_password_reset_token(token) == user_id
    assert service.consume_password_reset_token(token) is None


def test_a_link_code_works_once_and_surrounding_whitespace_is_ignored(service: DatabaseService) -> None:
    user_id = _user(service)
    code, _ = service.create_link_code(user_id)
    assert service.consume_link_code(f"  {code}\n") == user_id
    assert service.consume_link_code(code) is None


def test_the_stored_hash_itself_is_not_a_valid_token(service: DatabaseService) -> None:
    """A leaked row must not be replayable: looking up the hash hashes it again."""
    user_id = _user(service)
    token = service.create_password_reset_token(user_id)
    assert service.consume_password_reset_token(_sha(token)) is None
    assert service.consume_password_reset_token(token) == user_id


def test_an_expired_reset_token_is_refused(service: DatabaseService) -> None:
    user_id = _user(service)
    token = service.create_password_reset_token(user_id, ttl_minutes=-1)
    assert service.consume_password_reset_token(token) is None


def test_a_newer_reset_token_invalidates_the_older_one(service: DatabaseService) -> None:
    user_id = _user(service)
    older = service.create_password_reset_token(user_id)
    newer = service.create_password_reset_token(user_id)
    assert service.consume_password_reset_token(older) is None
    assert service.consume_password_reset_token(newer) == user_id


def test_a_newer_link_code_invalidates_the_older_one(service: DatabaseService) -> None:
    user_id = _user(service)
    older, _ = service.create_link_code(user_id)
    newer, _ = service.create_link_code(user_id)
    assert service.consume_link_code(older) is None
    assert service.consume_link_code(newer) == user_id


def test_using_a_reset_token_deletes_the_users_other_tokens(service: DatabaseService) -> None:
    """A second token of the same user (a concurrent issue) dies with the one used."""
    user_id = _user(service)
    token = service.create_password_reset_token(user_id)
    with service.session_factory() as session:
        session.execute(
            text(
                "INSERT INTO password_reset_tokens (user_id, token, expires_at) "
                "VALUES (:u, :t, (now() at time zone 'utc') + interval '1 hour')"
            ),
            {"u": user_id, "t": _sha(f"other-{user_id}")},
        )
        session.commit()
    assert service.consume_password_reset_token(token) == user_id
    assert _stored(service, "SELECT token FROM password_reset_tokens WHERE user_id = :u", user_id) == []


def _race(
    service: DatabaseService,
    consume: Callable[[str], Optional[int]],
    secret: str,
    table: str,
    user_id: int,
    n: int = 4,
) -> List[Optional[int]]:
    """Run ``n`` consumers of one secret at once, all lined up behind a row lock.

    Another transaction holds the row ``FOR UPDATE`` until every consumer is waiting on
    it, so each has passed any plain read before the first one can delete: a
    select-then-delete would hand the secret to all of them.
    """
    results: List[Optional[int]] = []
    lock = threading.Lock()

    def worker() -> None:
        result = consume(secret)
        with lock:
            results.append(result)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    with service.session_factory() as holder:
        holder.execute(text(f"SELECT 1 FROM {table} WHERE user_id = :u FOR UPDATE"), {"u": user_id})
        for t in threads:
            t.start()
        deadline = time.monotonic() + 10
        waiting = 0
        while waiting < n and time.monotonic() < deadline:
            with service.session_factory() as probe:
                waiting = int(
                    probe.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                        )
                    ).scalar_one()
                )
            time.sleep(0.02)
        assert waiting == n, f"only {waiting} of {n} consumers reached the row lock"
        holder.rollback()
    for t in threads:
        t.join()
    return results


def test_concurrent_reset_token_use_succeeds_exactly_once(service: DatabaseService) -> None:
    user_id = _user(service)
    token = service.create_password_reset_token(user_id)
    results = _race(service, service.consume_password_reset_token, token, "password_reset_tokens", user_id)
    assert sorted(results, key=lambda r: r is None) == [user_id, None, None, None]


def test_concurrent_link_code_use_succeeds_exactly_once(service: DatabaseService) -> None:
    user_id = _user(service)
    code, _ = service.create_link_code(user_id)
    results = _race(service, service.consume_link_code, code, "link_codes", user_id)
    assert sorted(results, key=lambda r: r is None) == [user_id, None, None, None]
