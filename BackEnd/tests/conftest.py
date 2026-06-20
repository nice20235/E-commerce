"""Shared pytest fixtures for the StepUp backend test-suite.

Run from the BackEnd/ directory:

    ./venv/bin/python -m pytest tests/ -v

Highlights of the isolation strategy:

* A single in-memory SQLite database is shared across the whole test session via
  SQLAlchemy's ``StaticPool`` (so every connection sees the same data), but every
  test starts from a clean schema: ``drop_all`` + ``create_all`` runs before each
  test. The application code commits liberally, so a naive "wrap each test in a
  transaction and roll back" approach would not work — recreating the schema per
  test gives perfect isolation regardless of how many commits the code under test
  performs.

* The FastAPI ``get_db`` dependency is overridden to use the test session factory.

* The in-memory cache and the in-process rate-limit buckets are reset before each
  test so cached auth contexts / rate-limit counters never leak between tests.

* No real Postgres, Redis, bank or RPC endpoint is ever touched. The acquiring
  client is mocked in the payment tests.

Test environment variables (DATABASE_URL, SECRET_KEY, RPC_PASSWORD, ...) are set
*before* the application package is imported, because importing ``app.core.config``
evaluates settings at import time and refuses to start with placeholder secrets.
"""

from __future__ import annotations

import os

# --- Configure the environment BEFORE importing any app module ---------------
# app.core.config reads these at import time and hard-fails on unsafe defaults.
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production-use-only")
os.environ.setdefault("RPC_USERNAME", "test_rpc_user")
os.environ.setdefault("RPC_PASSWORD", "test_rpc_password_strong")
os.environ.setdefault("DEBUG", "True")  # DEBUG=True keeps cookies non-Secure so http test client stores them
os.environ.setdefault("COOKIE_SECURE", "False")  # tests run over http
# Make rate limits effectively unlimited so functional tests don't trip 429s.
# The dedicated rate-limit tests override these in-process instead.
os.environ.setdefault("RATE_LIMIT_REQUESTS", "100000")
os.environ.setdefault("LOGIN_RATE_LIMIT", "100000")
# Allow the weak-secret guard to pass even though we provide a real one above.
os.environ.setdefault("ALLOW_WEAK_SECRET", "1")

import asyncio  # noqa: E402
import logging  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import AsyncIterator  # noqa: E402

# Silence the extremely chatty aiosqlite / app DEBUG logs during tests.
logging.getLogger("aiosqlite").setLevel(logging.WARNING)
logging.getLogger("app").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

# Import models so they register on Base.metadata, then the app itself.
from app.db.database import Base, get_db  # noqa: E402
import app.models.user  # noqa: E402,F401
import app.models.stepup  # noqa: E402,F401
import app.models.order  # noqa: E402,F401
import app.models.cart  # noqa: E402,F401
import app.models.transaction  # noqa: E402,F401

from app.main import app  # noqa: E402
from app.core.cache import cache  # noqa: E402


# ---------------------------------------------------------------------------
# Engine / session factory.
#
# A temp-FILE SQLite DB (not :memory:) is used deliberately: a file-backed DB
# gives every Session its own real connection (NullPool), so commits made by a
# request's session are immediately visible to the test's session — exactly like
# Postgres. A shared single-connection :memory: DB (StaticPool) instead leaks one
# transaction snapshot across concurrent sessions and produces stale reads.
# ---------------------------------------------------------------------------
_DB_FILE = Path(tempfile.gettempdir()) / "stepup_test.db"
if _DB_FILE.exists():
    _DB_FILE.unlink()

test_engine = create_async_engine(
    f"sqlite+aiosqlite:///{_DB_FILE}",
    connect_args={"check_same_thread": False},
    poolclass=NullPool,
)


# SQLite ignores ON DELETE SET NULL / CASCADE unless foreign keys are enabled
# per-connection. Postgres enforces them natively; enable them here so the
# category-cascade behaviour (category delete -> product.category_id = NULL)
# is exercised faithfully.
from sqlalchemy import event  # noqa: E402


@event.listens_for(test_engine.sync_engine, "connect")
def _enable_sqlite_fks(dbapi_connection, _connection_record):  # noqa: ANN001
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()

# Match the production session config exactly (expire_on_commit=False,
# autoflush=False) so the app code under test behaves as it does in production.
# Cross-session verification reads from the long-lived `db` fixture use the
# `reget` helper to bypass that session's identity-map cache.
TestSessionLocal = async_sessionmaker(
    test_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


@pytest.fixture(scope="session")
def event_loop():
    """Single event loop for the whole session (needed by the shared engine)."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="session", autouse=True)
def _cleanup_db_file():
    """Remove the temp SQLite file when the test session finishes."""
    yield
    for suffix in ("", "-wal", "-shm", "-journal"):
        f = Path(str(_DB_FILE) + suffix)
        if f.exists():
            try:
                f.unlink()
            except OSError:
                pass


@pytest_asyncio.fixture(autouse=True)
async def _fresh_schema_and_caches() -> AsyncIterator[None]:
    """Recreate the schema and clear all in-process state before every test."""
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    # Clear the in-memory cache so cached auth contexts don't leak between tests.
    await cache.clear()

    # Reset the in-process rate-limit / login-attempt buckets.
    import app.auth.routes as auth_routes
    import app.main as app_main

    auth_routes._login_attempts.clear()
    app_main._req_log.clear()
    app_main._rate_limit_locks.clear()

    yield


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncSession]:
    """A raw DB session for test setup/inspection (separate from request sessions)."""
    async with TestSessionLocal() as session:
        yield session


# Wire the application's get_db dependency to the test session factory.
async def _override_get_db() -> AsyncIterator[AsyncSession]:
    async with TestSessionLocal() as session:
        yield session


app.dependency_overrides[get_db] = _override_get_db


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    """Async HTTP client bound to the FastAPI app via ASGI transport.

    base_url uses http://testserver; cookies set by the app are stored on the
    client and replayed automatically, so auth "just works" once logged in.
    """
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac
