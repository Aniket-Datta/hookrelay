import os

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

_pool = None


def connect():
    """A one-off raw connection (used where a pooled connection is awkward)."""
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row,
                           autocommit=True)


def get_pool() -> ConnectionPool:
    """Process-wide connection pool; opened lazily on first use.

    Pooling gives the API cheap per-request connections and the worker automatic
    reconnection, so a dropped connection is replaced instead of crashing the loop.
    """
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            os.environ["DATABASE_URL"],
            min_size=int(os.environ.get("DB_POOL_MIN", "1")),
            max_size=int(os.environ.get("DB_POOL_MAX", "10")),
            kwargs={"row_factory": dict_row, "autocommit": True},
            open=True,
        )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None
