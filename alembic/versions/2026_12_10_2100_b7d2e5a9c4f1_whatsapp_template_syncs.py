"""whatsapp template syncs: every attempt to read an account's templates

Revision ID: b7d2e5a9c4f1
Revises: a1c4e7f2b9d3
Create Date: 2026-12-10 21:00:00
"""

import sqlalchemy as sa

from alembic import op

revision = "b7d2e5a9c4f1"
down_revision = "a1c4e7f2b9d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "whatsapp_template_syncs",
        sa.Column("business_account_id", sa.String(length=64), primary_key=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_trigger", sa.String(length=20), nullable=True),
        sa.Column("failures_in_a_row", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_table("whatsapp_template_syncs")
