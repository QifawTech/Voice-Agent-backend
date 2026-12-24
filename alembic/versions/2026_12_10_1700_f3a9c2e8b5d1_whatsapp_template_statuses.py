"""whatsapp template statuses

Which templates Meta has approved, per WhatsApp Business account and
language, copied by a sync (app/services/whatsapp_approvals.py). The resolver
reads this before every WhatsApp send so it never posts a template Meta will
refuse. A new table only; nothing existing changes.

Revision ID: f3a9c2e8b5d1
Revises: e7b2c4d9a1f0
Create Date: 2026-12-10 17:00:00
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f3a9c2e8b5d1"
down_revision = "e7b2c4d9a1f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "whatsapp_template_statuses",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("business_account_id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=512), nullable=False),
        sa.Column("language", sa.String(length=15), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("category", sa.String(length=30), nullable=True),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("buttons", postgresql.JSON(astext_type=sa.Text()), nullable=True),
        sa.Column("meta_template_id", sa.String(length=64), nullable=True),
        sa.Column("rejected_reason", sa.String(length=100), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "business_account_id", "name", "language", name="uq_whatsapp_template_status"
        ),
    )


def downgrade() -> None:
    op.drop_table("whatsapp_template_statuses")
