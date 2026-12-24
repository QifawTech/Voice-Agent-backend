"""add agents.deleted_at

An owner needs a way to get rid of an agent they no longer want. Removing the
row would cascade through people, reminders, occurrences, deliveries, customers
and invoices, and erase the answer to "was she reminded?" and "did he pay?".

So deleting an agent marks this column instead. The agent disappears from the
dashboard and sends nothing more, and its history stays readable in the
database.

Revision ID: d4f8a1c6e292
Revises: c9e4d2a7f153
Create Date: 2026-11-20 15:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "d4f8a1c6e292"
down_revision = "c9e4d2a7f153"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agents", "deleted_at")
