"""
Shared pytest fixtures for Diplomacy tests.

This module provides common fixtures used across test modules to ensure
consistent test setup and reduce code duplication.
"""

import pytest
import tempfile
import os
from typing import Generator, Dict, Any
from unittest.mock import Mock, MagicMock

# Load environment variables from .env file if it exists
# This allows tests to automatically pick up database URL configuration
# MUST happen before any database imports
try:
    from dotenv import load_dotenv
    # Look for .env file in the repository root (one level up from tests)
    project_root = os.path.join(os.path.dirname(__file__), '..')
    env_path = os.path.join(project_root, '.env')
    if os.path.exists(env_path):
        load_dotenv(env_path)
except ImportError:
    # python-dotenv not installed, skip .env loading
    pass

def _use_worker_database() -> None:
    """Under pytest-xdist, point this worker at its own database (``<db>_gw0``, ...).

    Fixtures truncate and recreate tables, so workers sharing one database would
    wipe each other's rows. The database is created from the server's ``postgres``
    maintenance database if missing (needs CREATEDB); the schema is then built by
    ``_ensure_db_schema`` exactly as for a single database. Without xdist
    (``PYTEST_XDIST_WORKER`` unset) nothing changes.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import SQLAlchemyError

    migrate = False
    for var in ("SQLALCHEMY_DATABASE_URL", "DIPLOMACY_DATABASE_URL"):
        raw = os.environ.get(var)
        if not raw:
            continue
        url = make_url(raw)
        if not url.database:
            continue
        name = f"{url.database}_{worker}"
        try:
            admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
            try:
                with admin.connect() as conn:
                    exists = conn.execute(
                        text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}
                    ).scalar()
                    if not exists:
                        conn.execute(text(f'CREATE DATABASE "{name}"'))
            finally:
                admin.dispose()
        except SQLAlchemyError as exc:  # unreachable DB: DB tests skip, as in a serial run
            print(f"conftest: could not prepare worker database {name}: {exc}")
            continue
        os.environ[var] = url.set(database=name).render_as_string(hide_password=False)
        migrate = True
    if migrate:
        # Migrate (not create_all): migration round-trip tests need alembic_version.
        import alembic.command
        import alembic.config

        root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
        cwd = os.getcwd()
        os.chdir(root)
        try:
            alembic.command.upgrade(alembic.config.Config(os.path.join(root, "alembic.ini")), "head")
        except SQLAlchemyError as exc:
            print(f"conftest: could not migrate worker database: {exc}")
        finally:
            os.chdir(cwd)


_use_worker_database()

# Set a test bot secret so /users/persistent_register works in tests.
# Uses setdefault so it doesn't override a value set in the real environment.
os.environ.setdefault("DIPLOMACY_BOT_SECRET", "test_bot_secret_for_tests")
# The bot's API client defaults to http://localhost:8000. Bot handler tests mock
# only the calls they expect; any other call must fail as "API unreachable", not
# reach a dev server that happens to be running there (which made eight bot tests
# fail locally while CI, with nothing on :8000, passed). Port 9 refuses connections.
os.environ.setdefault("DIPLOMACY_API_URL", "http://127.0.0.1:9")
# The bot's durable outbox (server/telegram_bot/outbox.py) opens a SQLite file
# under DIPLOMACY_BOT_DATA_DIR on first use. Point it at a throwaway directory
# so handler tests never write bot_data/ into the working tree. Set
# unconditionally, never with setdefault: the xdist controller imports this file
# first and its workers inherit the environment, so setdefault left every worker
# sharing one SQLite file, and one worker's `current_game` writes and per-test
# cleanup raced another's (a flaky "You're in 2 games" in test_telegram_hub).
os.environ["DIPLOMACY_BOT_DATA_DIR"] = tempfile.mkdtemp(
    prefix=f"diplomacy-bot-test-{os.environ.get('PYTEST_XDIST_WORKER', 'main')}-"
)

# bcrypt at its default cost (12) takes ~0.25 s per hash, and hundreds of tests
# register users: that alone was minutes of the suite. Tests hash at the minimum
# cost (4) instead. The hash format and checkpw path are unchanged, and
# tests/test_password_hash_cost.py checks that production still uses the default
# cost by calling the real gensalt. Patched here, before server modules import
# and precompute auth's dummy hash.
try:
    import bcrypt as _bcrypt

    REAL_BCRYPT_GENSALT = _bcrypt.gensalt

    def _fast_gensalt(rounds: int = 4, prefix: bytes = b"2b") -> bytes:
        return REAL_BCRYPT_GENSALT(rounds=rounds, prefix=prefix)

    _bcrypt.gensalt = _fast_gensalt
except ImportError:
    pass

# Initialize database schema BEFORE importing any database-dependent modules
# This ensures schema exists before pytest imports test modules that might connect to DB
_db_schema_initialized = False

def _ensure_db_schema():
    """Ensure database schema is initialized before tests run."""
    global _db_schema_initialized
    if _db_schema_initialized:
        return
    
    try:
        from sqlalchemy import create_engine, inspect, text
        db_url = os.environ.get("SQLALCHEMY_DATABASE_URL") or os.environ.get("DIPLOMACY_DATABASE_URL")
        
        if db_url:
            # Check if schema exists and is complete
            engine = create_engine(db_url)
            try:
                inspector = inspect(engine)
                tables = inspector.get_table_names()
                
                needs_schema_create = 'games' not in tables
                needs_column_update = False
                
                if 'users' in tables:
                    # Check if users table has all required columns
                    users_columns = [col['name'] for col in inspector.get_columns('users')]
                    required_columns = ['is_active', 'created_at', 'updated_at']
                    missing_columns = [col for col in required_columns if col not in users_columns]
                    if missing_columns:
                        needs_column_update = True
                    # Auth: users.email, link_codes, password_reset_tokens (run Alembic if missing)
                    if 'email' not in users_columns or 'link_codes' not in tables or 'password_reset_tokens' not in tables:
                        try:
                            import alembic.config
                            import alembic.command
                            _tests_dir = os.path.dirname(os.path.abspath(__file__))
                            _root = os.path.abspath(os.path.join(_tests_dir, ".."))
                            _alembic_ini = os.path.join(_root, "alembic.ini")
                            _cwd = os.getcwd()
                            try:
                                os.chdir(_root)
                                alembic_cfg = alembic.config.Config(_alembic_ini)
                                alembic.command.upgrade(alembic_cfg, "head")
                            finally:
                                os.chdir(_cwd)
                        except Exception:
                            pass  # tests may skip if auth schema missing
                
                if needs_schema_create or needs_column_update:
                    # Schema missing or incomplete, create/update it
                    from persistence.database import create_database_schema
                    schema_engine = create_database_schema(db_url)
                    schema_engine.dispose()
                    # Verify creation
                    verify_engine = create_engine(db_url)
                    verify_inspector = inspect(verify_engine)
                    verify_tables = verify_inspector.get_table_names()
                    verify_engine.dispose()
                    
                    if 'games' not in verify_tables:
                        print("⚠️  Warning: Could not initialize database schema. Tests requiring database will be skipped.")
                    else:
                        print("✅ Database schema initialized/updated before test collection")
                # If schema exists and is complete, no action needed
            except Exception as e:
                # If we can't check/create schema, that's okay - tests will skip
                pass
            finally:
                engine.dispose()
    except Exception:
        # If schema initialization fails, tests will handle it gracefully
        pass
    
    _db_schema_initialized = True

# Initialize schema immediately when conftest is loaded (before test collection)
_ensure_db_schema()

# Also use pytest_configure hook as a backup - runs very early in pytest lifecycle
def pytest_configure(config):
    """Pytest hook that runs before test collection - ensures schema is ready."""
    _ensure_db_schema()

# Now safe to import database-dependent modules
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Old-engine fixtures were removed in the M6 rewrite; the new engine is tested via
# tests/engine, tests/datc and tests/test_game_service.py.
# Legacy DB modules removed in spec-only implementation; keep tests resilient
Base = None  # type: ignore
SessionLocal = None  # type: ignore


def _get_db_url() -> str:
    """Get database URL if a reachable database is configured.

    Checks SQLALCHEMY_DATABASE_URL / DIPLOMACY_DATABASE_URL env vars, then the
    server.db_config default.  Unlike a simple URL check, this function also
    verifies that a TCP connection to the database host:port is possible so
    that @pytest.mark.skipif(not _get_db_url(), ...) skips correctly in
    environments where PostgreSQL is not running.
    """
    db_url = os.environ.get("SQLALCHEMY_DATABASE_URL") or os.environ.get("DIPLOMACY_DATABASE_URL")

    if not db_url:
        try:
            from server.db_config import SQLALCHEMY_DATABASE_URL as default_url
            if default_url and "localhost" in default_url:
                db_url = default_url
        except ImportError:
            pass

    if not db_url:
        return ""

    # Verify the database is actually reachable before returning the URL.
    import socket
    try:
        # Parse host and port from the URL (handles postgresql://user:pass@host:port/db)
        from urllib.parse import urlparse
        parsed = urlparse(db_url)
        host = parsed.hostname or "localhost"
        port = parsed.port or 5432
        sock = socket.create_connection((host, port), timeout=1)
        sock.close()
    except (OSError, ValueError):
        return ""

    return db_url


@pytest.fixture
def temp_db():
    """Optional database engine for tests that need it; skips if DB URL missing.
    
    To enable database-dependent tests, set one of these environment variables:
    - SQLALCHEMY_DATABASE_URL (e.g., postgresql+psycopg2://user:pass@localhost:5432/dbname)
    - DIPLOMACY_DATABASE_URL
    
    You can also create a .env file in the project root with:
    SQLALCHEMY_DATABASE_URL=postgresql+psycopg2://user:pass@localhost:5432/dbname
    """
    db_url = _get_db_url()
    if not db_url:
        pytest.skip(
            "Database URL not configured. Set SQLALCHEMY_DATABASE_URL or DIPLOMACY_DATABASE_URL "
            "environment variable, or create a .env file in the project root. "
            "Example: postgresql+psycopg2://user:pass@localhost:5432/dbname"
        )
    engine = create_engine(db_url, echo=False)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db_session(temp_db):
    """Create a database session for testing using sessionmaker; skips if not configured."""
    Session = sessionmaker(bind=temp_db)  # type: ignore
    session = Session()
    try:
        yield session
    finally:
        session.close()

@pytest.fixture
def mock_telegram_context():
    """Create a mock Telegram bot context for testing."""
    context = Mock()
    context.bot = Mock()
    context.user_data = {}
    context.chat_data = {}
    context.bot_data = {}
    
    # Mock common bot methods
    context.bot.send_message = Mock()
    context.bot.edit_message_text = Mock()
    context.bot.answer_callback_query = Mock()
    
    return context


@pytest.fixture
def mock_telegram_update():
    """Create a mock Telegram update for testing."""
    update = Mock()
    update.effective_user = Mock()
    update.effective_user.id = 12345
    update.effective_user.username = "testuser"
    update.effective_chat = Mock()
    update.effective_chat.id = 67890
    update.callback_query = None
    update.message = Mock()
    update.message.text = "/test"
    update.message.reply_text = Mock()
    update.message.reply_markup = Mock()
    
    return update


@pytest.fixture
def sample_orders():
    """Sample orders for testing."""
    return {
        "FRANCE": [
            {"type": "move", "unit": "A PAR", "target": "BUR", "status": "success"},
            {"type": "hold", "unit": "A MAR", "status": "success"},
            {"type": "support", "unit": "F BRE", "supporting": "A PAR", "supported_target": "BUR", "status": "success"}
        ],
        "GERMANY": [
            {"type": "move", "unit": "A BER", "target": "SIL", "status": "success"},
            {"type": "move", "unit": "A MUN", "target": "TYR", "status": "failed", "reason": "bounced"},
            {"type": "convoy", "unit": "F KIE", "target": "BAL", "via": ["BAL"], "status": "success"}
        ]
    }


@pytest.fixture
def mock_map():
    """Create a mock map object for testing."""
    mock_map = Mock()
    mock_map.provinces = {
        "PAR": Mock(type="land", is_supply_center=True),
        "MAR": Mock(type="land", is_supply_center=True),
        "BRE": Mock(type="coast", is_supply_center=True),
        "BER": Mock(type="land", is_supply_center=True),
        "MUN": Mock(type="land", is_supply_center=True),
        "KIE": Mock(type="coast", is_supply_center=True),
        "BUR": Mock(type="land", is_supply_center=True),
        "SIL": Mock(type="land", is_supply_center=True),
        "TYR": Mock(type="land", is_supply_center=True),
        "BAL": Mock(type="sea", is_supply_center=False)
    }
    
    # Mock adjacency data (bot/UI tests; optionally use real map adjacencies for consistency)
    mock_map.get_adjacency = Mock(return_value=["BUR", "PIC"])
    mock_map.get_coast_adjacency = Mock(return_value=["ENG"])
    
    return mock_map


@pytest.fixture(scope="session")
def test_data_dir():
    """Provide path to test data directory."""
    return os.path.join(os.path.dirname(__file__), "..", "..", "test_data")


@pytest.fixture
def cleanup_temp_files():
    """Fixture to clean up temporary files after tests."""
    temp_files = []
    
    def add_temp_file(filepath: str):
        temp_files.append(filepath)
    
    yield add_temp_file
    
    # Cleanup
    for filepath in temp_files:
        if os.path.exists(filepath):
            os.remove(filepath)


@pytest.fixture
def api_client():
    """Return a FastAPI TestClient for integration tests that need a running app."""
    from fastapi.testclient import TestClient
    from server._api_module import app
    return TestClient(app)


@pytest.fixture
def auth_headers(api_client):
    """Register a test user and return Bearer auth headers.

    Use this fixture in tests that call endpoints protected by require_bot_or_user.
    """
    import time
    email = f"testuser_{int(time.time() * 1000)}@example.com"
    db_url = _get_db_url()
    if not db_url:
        pytest.skip("Database URL not configured")
    reg = api_client.post("/auth/register", json={"email": email, "password": "testpass123"})
    assert reg.status_code == 200, f"Failed to register test user: {reg.text}"
    token = reg.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def reset_auth_rate_limiters():
    """Clear all in-memory auth rate-limit buckets before each test.

    Covers /auth/login, /auth/token, /auth/register, and /auth/telegram/link --
    all share the same module-level dict in server.api.routes.auth (see
    `_rate_limit_attempts`), which otherwise accumulates across the whole
    test session and causes 429s once the real thresholds are crossed by
    tests that register/log in repeatedly from the same TestClient IP.
    """
    try:
        from server.api.routes.auth import reset_rate_limits
        reset_rate_limits()
    except ImportError:
        pass
    yield
    try:
        from server.api.routes.auth import reset_rate_limits
        reset_rate_limits()
    except ImportError:
        pass


@pytest.fixture(autouse=True)
def _reset_province_name_cache():
    """Clear the bot's process-wide province-name cache around every test.

    `telegram_bot.orders` fetches `GET /maps/{map}/provinces` once per process and
    caches it in a module global (G2). Without this, whichever test happens to run
    first pays the HTTP call and every later test sees a warm cache — so the number
    of `api_get` calls a bot test observes depends on test *order*. That is exactly
    how `test_convoy_functions.py`'s `assert_called_once_with` passed locally and
    failed only when the suite order shifted.
    """
    try:
        from server.telegram_bot.orders import _reset_province_names_cache
    except ImportError:
        yield
        return
    _reset_province_names_cache()
    yield
    _reset_province_names_cache()


@pytest.fixture(autouse=True)
def _forget_current_games():
    """Forget every player's remembered "current game" and cached game list before each test.

    Also clears the per-user games cache (``user_games_cache``: what
    ``game_context.fetch_user_games`` falls back to and ``resolve_game_and_power``
    reads) and ``notifications._photo_file_ids``. A test that mocks only part of a
    handler's API calls must fail on its own, not pass because an earlier test
    warmed one of these.

    The bot keeps it in its SQLite file, which is shared by the whole session
    (``DIPLOMACY_BOT_DATA_DIR`` above), and bot tests reuse the same fake
    Telegram ids -- so a game one test opened would silently become another
    test's default game.
    """
    try:
        from server.telegram_bot import outbox as bot_outbox
    except ImportError:
        yield
        return
    if bot_outbox._outbox is not None:
        bot_outbox._outbox._conn.execute("DELETE FROM current_game")
        bot_outbox._outbox._conn.execute("DELETE FROM user_games_cache")
    try:
        from server.telegram_bot import notifications
    except ImportError:
        pass
    else:
        notifications._photo_file_ids.clear()
    yield


# Markers for test categorization
pytestmark = [
    pytest.mark.unit,  # Default to unit tests
]


@pytest.fixture(scope="session", autouse=True)
def _isolated_map_cache(tmp_path_factory: pytest.TempPathFactory) -> Generator[None, None, None]:
    """Give the session its own empty map cache.

    ``MapCache`` otherwise writes to the fixed ``/tmp/diplomacy_map_cache``, so a
    renderer test can pass against a PNG an earlier run of different code left
    there. The module-level cache is repointed (and emptied) for the session and
    restored afterwards."""
    from rendering import cache as map_cache_module

    cache = map_cache_module._map_cache
    saved = (cache.cache_dir, cache.cache, cache.access_times)
    cache.cache_dir = str(tmp_path_factory.mktemp("map_cache"))
    cache.cache, cache.access_times = {}, {}
    yield
    cache.cache_dir, cache.cache, cache.access_times = saved
