"""Integration-test fixtures: a real PostgreSQL test database.

The suite talks to the same Postgres the app uses (the compose ``db`` service),
but on a throwaway ``hook_test`` database so tests never touch real data. The
database is created once per session from ``app/schema.sql`` and dropped at the
end; each test gets a connection with the tables truncated for isolation.
"""
import importlib
import os
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from app import db

SCHEMA = (Path(db.__file__).parent / "schema.sql").read_text()
TEST_DB = "hook_test"


def _dsn(dbname: str) -> str:
    """The app's DATABASE_URL with its database name swapped out."""
    params = conninfo_to_dict(os.environ["DATABASE_URL"])
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture(scope="session")
def test_dsn():
    """Create ``hook_test`` from the schema, yield its DSN, drop it after."""
    admin = _dsn("postgres")  # maintenance db: can't create/drop the one you're on
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    dsn = _dsn(TEST_DB)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(SCHEMA)
    yield dsn
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")


def _truncate(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("TRUNCATE events, endpoints RESTART IDENTITY CASCADE")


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
    """FastAPI TestClient wired to the test DB with a known API key.

    ``app.api`` reads API_KEY at import time and the DB URL at call time, so we
    set both env vars and (re)import the module before building the client.
    """
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    monkeypatch.setenv("API_KEY", "test-key")
    _truncate(test_dsn)

    import app.api as api

    importlib.reload(api)
    from fastapi.testclient import TestClient

    with TestClient(api.app) as tc:  # lifespan re-applies the (idempotent) schema
        yield tc
