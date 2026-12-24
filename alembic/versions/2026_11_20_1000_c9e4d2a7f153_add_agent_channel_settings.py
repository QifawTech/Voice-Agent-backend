"""add agent_channel_settings

Until now every reminder and every payment chase went out from the platform's
own WhatsApp number, mailbox and caller id. A clinic reminding Amma about her
9pm tablet wants it to arrive from the clinic. This table holds each agent's
own sending details, one row per channel.

Passwords and tokens are stored encrypted in `secrets_encrypted`, never in
`config`. An agent with no row keeps using the platform settings in `.env`, so
this migration changes nothing for anyone until they save something.

Revision ID: c9e4d2a7f153
Revises: b3736ee0b65d
Create Date: 2026-11-20 10:00:00.000000
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c9e4d2a7f153"
down_revision = "b3736ee0b65d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_channel_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "agent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column(
            "is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column(
            "config",
            postgresql.JSON(),
            nullable=False,
            server_default=sa.text("'{}'::json"),
        ),
        sa.Column("secrets_encrypted", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "agent_id", "channel", name="uq_agent_channel_settings"
        ),
    )


def downgrade() -> None:
    op.drop_table("agent_channel_settings")
