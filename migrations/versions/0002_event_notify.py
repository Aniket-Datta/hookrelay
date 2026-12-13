"""event-ready NOTIFY trigger

Revision ID: 0002_event_notify
Revises: 0001_baseline
Create Date: 2026-12-13

Fires pg_notify('events_ready') after every INSERT on events so idle workers
wake immediately instead of polling on a fixed timer.
"""

from alembic import op

revision = "0002_event_notify"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION notify_event_ready() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('events_ready', '');
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER events_notify_insert AFTER INSERT ON events
        FOR EACH ROW EXECUTE FUNCTION notify_event_ready();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS events_notify_insert ON events;")
    op.execute("DROP FUNCTION IF EXISTS notify_event_ready();")
