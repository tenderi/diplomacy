"""
RESTful API server for Diplomacy game management and integration (e.g., Telegram bot).

This module provides the main FastAPI application and registers all route modules.
Route modules are organized by functionality:
- games: Game management endpoints
- orders: Order submission and retrieval
- users: User registration and session management
- messages: Private and broadcast messaging
- maps: Map image generation
- admin: Administrative endpoints
- auth: Register, login, JWT, link Telegram
"""
import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from typing import Dict, Any
import contextlib
from contextlib import asynccontextmanager
import asyncio
import logging
from sqlalchemy.exc import SQLAlchemyError

from .db_config import SQLALCHEMY_DATABASE_URL
from .api import shared as _api_shared
from .api.shared import deadline_scheduler, db_service
from .daide.server import DaideServer, DEFAULT_PORT as DAIDE_DEFAULT_PORT
from .response_cache import invalidate_cache

from .api.idempotency import IdempotencyMiddleware
from .api.error_log import ServerErrorLogMiddleware
from .api.access_log import QuietAccessLogMiddleware, install_access_log_filter

# Import route modules
from .api.routes import games, orders, users, messages, maps, admin, channels, auth, waiting_list, bot_outbox, archive, feedback, sandbox

# Set up logger
logger = logging.getLogger("diplomacy.server.api")

# --- Database Schema Initialization ---
def _initialize_database_schema():
    """Initialize database schema if it doesn't exist. Can be called synchronously.
    
    This function:
    - Checks if the database schema (tables) exists
    - Creates the schema if it doesn't exist
    - Logs errors but doesn't crash the server (endpoints will handle gracefully)
    """
    try:
        from persistence.database import create_database_schema
        from sqlalchemy import create_engine, inspect
        from sqlalchemy.exc import OperationalError, ProgrammingError
        
        db_url = SQLALCHEMY_DATABASE_URL
        if not db_url:
            logging.warning("SQLALCHEMY_DATABASE_URL not set. Database-dependent endpoints will fail.")
            return
        
        try:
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
                        logging.info(f"Users table missing columns: {missing_columns}, updating schema...")
                
                if 'games' in tables:
                    # Check if games table has channel columns
                    games_columns = [col['name'] for col in inspector.get_columns('games')]
                    required_channel_columns = ['channel_id', 'channel_settings']
                    missing_channel_columns = [col for col in required_channel_columns if col not in games_columns]
                    if missing_channel_columns:
                        needs_column_update = True
                        logging.info(f"Games table missing channel columns: {missing_channel_columns}, updating schema...")
                
                if needs_schema_create or needs_column_update:
                    if needs_column_update:
                        logging.info("Database schema missing columns, updating schema on startup...")
                    else:
                        logging.info("Database schema not found, creating schema on startup...")
                    try:
                        schema_engine = create_database_schema(db_url)
                        schema_engine.dispose()
                        # Verify with a fresh connection
                        verify_engine = create_engine(db_url)
                        verify_inspector = inspect(verify_engine)
                        verify_tables = verify_inspector.get_table_names()
                        verify_engine.dispose()
                        if 'games' in verify_tables:
                            logging.info("✅ Database schema initialized/updated successfully")
                        else:
                            logging.error("❌ Schema creation reported success but verification failed - tables still missing")
                    except Exception as schema_error:
                        logging.error(f"❌ Failed to create database schema: {schema_error}")
                        logging.error(f"   Database URL: {db_url.split('@')[1] if '@' in db_url else 'hidden'}")
                        raise
                else:
                    logging.info("✅ Database schema already exists")
            except (OperationalError, ProgrammingError) as db_error:
                logging.error(f"❌ Database connection error during schema check: {db_error}")
                logging.error(f"   Database URL: {db_url.split('@')[1] if '@' in db_url else 'hidden'}")
                logging.error("   Check that PostgreSQL is running and the database URL is correct")
            except Exception:  # noqa: BLE001 -- boundary: startup must not crash on a schema check
                logging.exception("❌ Unexpected error checking database schema")
            finally:
                engine.dispose()
        except SQLAlchemyError:
            logging.exception("❌ Failed to create database engine")
            logging.error(f"   Database URL: {db_url.split('@')[1] if '@' in db_url else 'hidden'}")
    except ImportError as import_error:
        logging.error(f"❌ Failed to import database modules: {import_error}")
        logging.error("   Ensure persistence.database module is available")
    except Exception:  # noqa: BLE001 -- boundary: log but don't crash; endpoints handle it gracefully
        logging.exception("❌ Database schema initialization failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI lifespan context manager.
    Starts the deadline_scheduler background task on app startup and ensures clean shutdown.
    Also ensures database schema is initialized before handling requests.
    """
    # Initialize database schema on startup (synchronous operation)
    _initialize_database_schema()

    task = asyncio.create_task(deadline_scheduler())

    # DAIDE listener (Track D, D4): one game per listener, following the
    # daide_protocol.DAIDEServer default of port 8432 (overridable via
    # DIPLOMACY_DAIDE_PORT, mainly so tests/CI running multiple app instances
    # don't fight over the same port). start() only binds the socket -- it
    # does not create a game (see DaideServer.start()'s docstring for why:
    # this repo auto-deploys to prod on every merge to main, and eager
    # creation would mint an orphan game row on every single restart).
    # With resume=True it re-attaches to the newest DAIDE game if that is
    # still active (EK3) -- a read, never a new row.
    # Startup failure (port in use, ...) is logged and swallowed rather than
    # crashing the whole API -- DAIDE is one integration among several this
    # process serves, not a prerequisite for the others.
    # Recorded so sync routes on worker threads can hand coroutines to this loop.
    _api_shared.main_loop = asyncio.get_running_loop()
    daide_port = int(os.environ.get("DIPLOMACY_DAIDE_PORT", str(DAIDE_DEFAULT_PORT)))
    _api_shared.daide_server = DaideServer(
        _api_shared.game_service,
        db_service=_api_shared.db_service,
        port=daide_port,
        on_draw_vote=_api_shared.after_draw_vote,
        on_orders_changed=lambda game_id: invalidate_cache(f"games/{game_id}"),
        on_turn_ready=_api_shared.maybe_auto_process,
        on_draw_ended=_api_shared.after_draw_ended,
        # EK3: re-attach to a still-active DAIDE game after a restart, and key
        # its stored passcode verifiers with a secret that outlives one.
        passcode_key=auth.JWT_SECRET.encode(),
        resume=True,
    )
    try:
        await _api_shared.daide_server.start()
    except Exception:  # noqa: BLE001 -- boundary: DAIDE is one integration among several; its failure must not stop the API
        logger.exception("DAIDE listener failed to start on port %s", daide_port)
        _api_shared.daide_server = None

    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        if _api_shared.daide_server is not None:
            with contextlib.suppress(Exception):
                await _api_shared.daide_server.stop()
            _api_shared.daide_server = None

# Initialize schema immediately when module is imported (for TestClient compatibility)
# TestClient doesn't always trigger lifespan, so initialize here as well
_initialize_database_schema()

# Swagger UI, ReDoc and the OpenAPI schema. On for local development; the
# production compose file sets DIPLOMACY_API_DOCS=0 so the public site does not
# publish a map of every endpoint (and Swagger's CDN assets would need a
# looser Content-Security-Policy anyway).
_API_DOCS = os.environ.get("DIPLOMACY_API_DOCS", "1") != "0"
app = FastAPI(
    title="Diplomacy Server API",
    version="5.47.0",
    lifespan=lifespan,
    docs_url="/docs" if _API_DOCS else None,
    redoc_url="/redoc" if _API_DOCS else None,
    openapi_url="/openapi.json" if _API_DOCS else None,
)

# CORS
_cors_origins = os.environ.get("DIPLOMACY_CORS_ORIGINS", "*").strip()
_origins = [o.strip() for o in _cors_origins.split(",") if o.strip()] if _cors_origins != "*" else ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Replay-safe writes for the bot's retry queue. Reads ``BOT_SECRET`` and
# ``db_service`` through ``_api_shared`` at request time so tests that
# monkeypatch either see the change.
app.add_middleware(
    IdempotencyMiddleware,
    get_db=lambda: _api_shared.db_service,
    get_secret=lambda: _api_shared.BOT_SECRET,
)

# Every 5xx is logged at ERROR -- including an ``HTTPException(500)`` a route
# raised on purpose, which nothing else logs -- so it reaches the journal and,
# with DIPLOMACY_ADMIN_TELEGRAM_ID set, the maintainer (install_admin_alerts).
app.add_middleware(ServerErrorLogMiddleware)
_api_shared.install_admin_alerts()

# Healthy health checks and empty bot polls stay out of uvicorn's access log;
# errors on those paths do not. Added last, so it is the outermost middleware
# and wraps the very ``send`` uvicorn logs from (``api/access_log.py``).
app.add_middleware(QuietAccessLogMiddleware)
install_access_log_filter()

# Register all route modules
app.include_router(games.router)
app.include_router(orders.router)
app.include_router(users.router)
app.include_router(messages.router)
app.include_router(maps.router)
app.include_router(admin.router)
app.include_router(channels.router, tags=["channels"])
app.include_router(auth.router)
app.include_router(waiting_list.router, tags=["waiting-list"])
app.include_router(bot_outbox.router, tags=["bot-outbox"])
app.include_router(archive.router, tags=["archive"])
app.include_router(feedback.router, tags=["feedback"])
app.include_router(sandbox.router, tags=["sandbox"])

# --- Core System Endpoints ---
@app.get("/scheduler/status")
def scheduler_status() -> Dict[str, Any]:
    """
    Simple endpoint to verify that the API is running and the scheduler is active.
    """
    return {"status": "ok", "scheduler": {"status": "running", "mode": "lifespan"}}

@app.get("/healthz")
def healthz() -> Any:
    """Kubernetes-style liveness probe."""
    try:
        db_service.execute_query('SELECT 1')
        return {"status": "ok"}
    except SQLAlchemyError:
        logger.exception("Health check failed")  # the driver message names hosts and the db user: keep it out of the public body
        return JSONResponse(status_code=500, content={"status": "error"})

@app.get("/health")
def health_check() -> Any:
    try:
        db_service.execute_query('SELECT 1')
        return {"status": "ok"}
    except SQLAlchemyError:
        logger.exception("Health check failed")  # the driver message names hosts and the db user: keep it out of the public body
        return JSONResponse(status_code=500, content={"status": "error"})

@app.get("/version")
def version() -> Dict[str, str]:
    """Simple version endpoint for diagnostics."""
    return {"version": app.version}

@app.get("/", response_class=HTMLResponse)
def root() -> HTMLResponse:
    """The API answers at its root with where to look; the web app is served by nginx."""
    return HTMLResponse(
        content="""
        <html>
        <head><title>Diplomacy API</title></head>
        <body>
            <h1>Diplomacy Game Server API</h1>
            <p>API is running. Available endpoints:</p>
            <ul>
                <li><a href="/docs">API Documentation (Swagger, when enabled)</a></li>
                <li><a href="/health">Health Check</a></li>
            </ul>
        </body>
        </html>
        """,
        status_code=200,
    )

if __name__ == "__main__":
    import uvicorn
    # Note: Import path is server.api_module:app to avoid conflict with server.api package
    # For uvicorn CLI, use: uvicorn server.api_module:app
    # nosec B104 -- deliberate: the service runs behind nginx (another container) and must accept
    # connections from outside the host; binding loopback would break production.
    uvicorn.run(app, host="0.0.0.0", port=8000, reload=True)  # nosec B104
