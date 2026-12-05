"""Alembic environment: online migrations against DATABASE_URL."""

import os

from alembic import context
from sqlalchemy import engine_from_config, pool

config = context.config

# Hand-written migrations, so no model metadata to autogenerate against.
target_metadata = None


def _url() -> str:
    url = config.get_main_option("sqlalchemy.url") or os.environ["DATABASE_URL"]
    # psycopg3 is the driver; libpq-style URLs need the explicit dialect.
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section) or {}
    section["sqlalchemy.url"] = _url()
    engine = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
