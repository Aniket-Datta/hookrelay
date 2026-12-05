"""baseline schema

Revision ID: 0001_baseline
Revises:
Create Date: 2025-01-01 00:00:00

Reproduces the schema previously applied from app/schema.sql so the database is
now managed entirely through migrations.
"""

import sqlalchemy as sa
from alembic import op

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

_NOW = sa.text("now()")
_TS = sa.TIMESTAMP(timezone=True)


def upgrade() -> None:
    op.create_table(
        "customers",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("api_key_hash", sa.Text, nullable=False, unique=True),
        sa.Column("created_at", _TS, nullable=False, server_default=_NOW),
    )
    op.create_table(
        "endpoints",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("customer_id", sa.BigInteger,
                  sa.ForeignKey("customers.id"), nullable=False),
        sa.Column("url", sa.Text, nullable=False),
        sa.Column("secret_current", sa.Text, nullable=False),
        sa.Column("secret_previous", sa.Text),
        sa.Column("secret_expires_at", _TS),
        sa.Column("created_at", _TS, nullable=False, server_default=_NOW),
    )
    op.create_table(
        "events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("endpoint_id", sa.BigInteger,
                  sa.ForeignKey("endpoints.id"), nullable=False),
        sa.Column("idempotency_key", sa.Text, nullable=False),
        sa.Column("payload", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default="6"),
        sa.Column("next_attempt_at", _TS, nullable=False, server_default=_NOW),
        sa.Column("last_status", sa.Integer),
        sa.Column("last_error", sa.Text),
        sa.Column("created_at", _TS, nullable=False, server_default=_NOW),
        sa.CheckConstraint(
            "status IN ('pending', 'delivering', 'delivered', 'dead')",
            name="events_status_check"),
        sa.UniqueConstraint("endpoint_id", "idempotency_key",
                            name="events_endpoint_id_idempotency_key_key"),
    )
    op.create_index("events_due", "events", ["next_attempt_at"],
                    postgresql_where=sa.text("status IN ('pending', 'delivering')"))
    op.create_table(
        "delivery_attempts",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("event_id", sa.BigInteger,
                  sa.ForeignKey("events.id"), nullable=False),
        sa.Column("attempt_no", sa.Integer, nullable=False),
        sa.Column("status_code", sa.Integer),
        sa.Column("error", sa.Text),
        sa.Column("duration_ms", sa.Integer, nullable=False),
        sa.Column("created_at", _TS, nullable=False, server_default=_NOW),
    )
    op.create_index("delivery_attempts_event", "delivery_attempts",
                    ["event_id", "id"])


def downgrade() -> None:
    op.drop_index("delivery_attempts_event", table_name="delivery_attempts")
    op.drop_table("delivery_attempts")
    op.drop_index("events_due", table_name="events")
    op.drop_table("events")
    op.drop_table("endpoints")
    op.drop_table("customers")
