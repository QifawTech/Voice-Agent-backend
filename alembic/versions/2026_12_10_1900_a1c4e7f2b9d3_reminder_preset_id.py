"""reminder preset id

Records which preset filled a reminder's form ("passport"), so that a
renewal or expiry reminder with no reason of its own can give the preset's
default reason. Nullable; existing reminders keep NULL and fall back to the
intent's default reason.

Revision ID: a1c4e7f2b9d3
Revises: f3a9c2e8b5d1
Create Date: 2026-12-10 19:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "a1c4e7f2b9d3"
down_revision = "f3a9c2e8b5d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("reminders", sa.Column("preset_id", sa.String(length=60), nullable=True))


def downgrade() -> None:
    op.drop_column("reminders", "preset_id")
