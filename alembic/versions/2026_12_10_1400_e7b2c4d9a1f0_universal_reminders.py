"""universal reminders: intent, optional details, stage and anchor

The problem: a reminder knew when to fire but not what it was for, so a
passport, a flight and a birthday all got "Your X is due on DATE". And marking
one month's bill paid could not close that month's follow-ups without either
closing nothing or closing every month.

reminders gains:
    intent          pay, renew, attend, depart... (null = read from category)
    amount, currency, reason, instructions   optional details, never sent empty
    lead_minutes    send this long before the event's own time (default 0)
    follow_up_days  bounded follow-ups after the date, e.g. [1, 3, 7]

occurrences gains:
    stage           advance | due | overdue
    anchor_date     the date this moment is about, so "done" closes only its
                    own month

Every new column is nullable or has a default, so existing rows are untouched
and behave exactly as before. No data is rewritten.

Revision ID: e7b2c4d9a1f0
Revises: d4f8a1c6e292
Create Date: 2026-12-10 14:00:00.000000
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e7b2c4d9a1f0"
down_revision = "d4f8a1c6e292"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("reminders", sa.Column("intent", sa.String(30), nullable=True))
    op.add_column("reminders", sa.Column("amount", sa.Numeric(14, 2), nullable=True))
    op.add_column("reminders", sa.Column("currency", sa.String(3), nullable=True))
    op.add_column("reminders", sa.Column("reason", sa.Text(), nullable=True))
    op.add_column("reminders", sa.Column("instructions", sa.Text(), nullable=True))
    op.add_column(
        "reminders",
        sa.Column("lead_minutes", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "reminders",
        sa.Column("follow_up_days", postgresql.JSON(), nullable=True),
    )

    op.add_column("occurrences", sa.Column("stage", sa.String(10), nullable=True))
    op.add_column("occurrences", sa.Column("anchor_date", sa.Date(), nullable=True))
    # "Close every open moment for this reminder and this date" runs on every
    # answer, so it gets an index.
    op.create_index(
        "ix_occurrences_reminder_anchor",
        "occurrences",
        ["reminder_id", "anchor_date"],
    )


def downgrade() -> None:
    op.drop_index("ix_occurrences_reminder_anchor", table_name="occurrences")
    op.drop_column("occurrences", "anchor_date")
    op.drop_column("occurrences", "stage")
    op.drop_column("reminders", "follow_up_days")
    op.drop_column("reminders", "lead_minutes")
    op.drop_column("reminders", "instructions")
    op.drop_column("reminders", "reason")
    op.drop_column("reminders", "currency")
    op.drop_column("reminders", "amount")
    op.drop_column("reminders", "intent")
