"""Integration-test fixtures: a real PostgreSQL test database.

The suite talks to the same Postgres the app uses (the compose ``db`` service),
but on a throwaway ``hook_test`` database so tests never touch real data. The
database is created once per session and its schema is built by running the
Alembic migrations (the same path production uses), then dropped at the end;
each test gets a connection with the tables truncated for isolation.
"""
import importlib
import os
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

# setdefault, not setenv: never clobber a real compose-provided key, or encrypt
# (seed) and decrypt (worker) would use different keys within the same test.
os.environ.setdefault("ENCRYPTION_KEY", "GLiKiVGfadZxy8X4g9WIkprcVhgy-KqHnCnSqBkZQCs=")

from app import db

REPO_ROOT = Path(db.__file__).resolve().parent.parent
TEST_DB = "hook_test"
ADMIN_KEY = "admin-test-key"


def _dsn(dbname: str) -> str:
    """The app's DATABASE_URL with its database name swapped out."""
    params = conninfo_to_dict(os.environ["DATABASE_URL"])
    params["dbname"] = dbname
    return make_conninfo(**params)


def _sqlalchemy_url(dbname: str) -> str:
    """A SQLAlchemy/psycopg3 URL for ``dbname``, from the app's DATABASE_URL."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(os.environ["DATABASE_URL"])
    url = urlunsplit(parts._replace(path=f"/{dbname}"))
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def _run_migrations(dbname: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", _sqlalchemy_url(dbname))
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session")
def test_dsn():
    """Create ``hook_test``, build its schema via migrations, drop it after."""
    admin = _dsn("postgres")  # maintenance db: can't create/drop the one you're on
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    _run_migrations(TEST_DB)
    yield _dsn(TEST_DB)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")


def _truncate(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("TRUNCATE events, endpoints, customers RESTART IDENTITY CASCADE")


@pytest.fixture
def conn(test_dsn):
    """A fresh autocommit connection to an empty test DB."""
    _truncate(test_dsn)
    with psycopg.connect(test_dsn, row_factory=dict_row, autocommit=True) as c:
        yield c


@pytest.fixture
def connect(test_dsn):
    """Factory for extra connections (concurrency tests). Closed at teardown."""
    opened = []

    def _make(**kwargs):
        c = psycopg.connect(test_dsn, row_factory=dict_row, **kwargs)
        opened.append(c)
        return c

    yield _make
    for c in opened:
        c.close()


@pytest.fixture
def client(test_dsn, monkeypatch):
    """FastAPI TestClient wired to the test DB with a known admin key.

    ``app.api`` reads ADMIN_API_KEY at import time and the DB URL at call time, so
    we set both env vars and (re)import the module before building the client.
    """
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    _truncate(test_dsn)

    db.close_pool()  # the process-global pool is keyed on DATABASE_URL; rebuild it

    import app.api as api

    importlib.reload(api)
    from fastapi.testclient import TestClient

    with TestClient(api.app) as tc:  # lifespan opens the pool against the test DB
        yield tc
    db.close_pool()


def mint_customer(client, name="acme"):
    """Mint a customer via the admin route and return its one-time API key."""
    resp = client.post(
        "/customers", json={"name": name}, headers={"X-API-Key": ADMIN_KEY}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["api_key"]


@pytest.fixture
def auth(client):
    """Per-customer auth header for data routes (one freshly minted customer)."""
    return {"X-API-Key": mint_customer(client)}


@pytest.fixture
def auth2(client):
    """A second customer's auth header, for cross-customer isolation tests."""
    return {"X-API-Key": mint_customer(client, name="globex")}


@pytest.fixture
def rds(monkeypatch):
    """Isolated Redis for limiter/breaker tests: a throwaway logical DB, flushed.

    Reuses the compose ``redis`` service but on DB 15 so limiter/breaker state can
    never collide with the app (DB 0) or leak between tests.
    """
    base = os.environ.get("REDIS_URL", "redis://redis:6379/0").rsplit("/", 1)[0]
    monkeypatch.setenv("REDIS_URL", f"{base}/15")

    from app import redis_client

    redis_client._client = None
    r = redis_client.get_client()
    r.flushdb()
    yield r
    r.flushdb()
    redis_client._client = None
