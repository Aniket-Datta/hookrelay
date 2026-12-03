import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


def connect():
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row,
                           autocommit=True)


def init_schema():
    with connect() as conn:
        conn.execute((Path(__file__).parent / "schema.sql").read_text())
