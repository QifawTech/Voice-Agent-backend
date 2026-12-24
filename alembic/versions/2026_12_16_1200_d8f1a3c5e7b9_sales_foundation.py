"""sales assistant foundation

The problem: a customer writes to a business's WhatsApp and there is nowhere
to put the message, nobody who knows which business it was for, and no record
of whether the reply went out.

This adds the four Sales Assistant tables (settings, contacts, conversations,
messages) and two indexed columns on agent_channel_settings, so the webhook can
find which business owns a WhatsApp number without reading every row's JSON.

Existing rows are backfilled from their config JSON. Nothing about reminders,
payment chases or the restaurant product changes: no existing column is
altered or dropped, and every new table is empty.

Revision ID: d8f1a3c5e7b9
Revises: b7d2e5a9c4f1
Create Date: 2026-12-16 12:00:00.000000
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d8f1a3c5e7b9"
down_revision = "b7d2e5a9c4f1"
branch_labels = None
depends_on = None


def _uuid(name: str, *args, **kw):
    return sa.Column(name, postgresql.UUID(as_uuid=True), *args, **kw)


def _ts(name: str, nullable: bool = True):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    # ---- who owns which WhatsApp number ----
    op.add_column(
        "agent_channel_settings", sa.Column("phone_number_id", sa.String(64), nullable=True)
    )
    op.add_column(
        "agent_channel_settings", sa.Column("business_account_id", sa.String(64), nullable=True)
    )
    op.create_index(
        "ix_agent_channel_settings_phone_number_id",
        "agent_channel_settings",
        ["phone_number_id"],
    )
    # Backfill from what owners already saved. NULLIF keeps an empty string
    # from looking like a real id.
    op.execute(
        """
        UPDATE agent_channel_settings
           SET phone_number_id = NULLIF(config->>'phone_number_id', ''),
               business_account_id = NULLIF(config->>'business_account_id', '')
         WHERE channel = 'whatsapp'
        """
    )

    # ---- sales tables ----
    op.create_table(
        "sales_settings",
        _uuid("agent_id", sa.ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("config", postgresql.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
    )

    op.create_table(
        "sales_contacts",
        _uuid("id", primary_key=True),
        _uuid("agent_id", sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("wa_id", sa.String(32), nullable=False),
        sa.Column("profile_name", sa.String(255), nullable=True),
        sa.Column("language", sa.String(20), nullable=True),
        sa.Column("is_simulated", sa.Boolean(), nullable=False, server_default=sa.false()),
        _ts("opted_out_at"),
        sa.Column("opt_out_reason", sa.Text(), nullable=True),
        _ts("marketing_opt_in_at"),
        sa.Column("marketing_opt_in_source", sa.String(100), nullable=True),
        _ts("first_seen_at", nullable=False),
        _ts("last_seen_at", nullable=False),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
        sa.UniqueConstraint("agent_id", "wa_id", name="uq_sales_contacts_agent_wa"),
    )

    op.create_table(
        "sales_conversations",
        _uuid("id", primary_key=True),
        _uuid("agent_id", sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        _uuid("contact_id", sa.ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("phone_number_id", sa.String(64), nullable=False),
        sa.Column("mode", sa.String(10), nullable=False, server_default="ai"),
        sa.Column("is_simulated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("referral", postgresql.JSON(), nullable=True),
        _ts("last_inbound_at"),
        _ts("last_processed_inbound_at"),
        _ts("last_outbound_at"),
        sa.Column("unread_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("needs_attention", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("attention_reason", sa.Text(), nullable=True),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
        sa.UniqueConstraint(
            "agent_id", "contact_id", name="uq_sales_conversations_agent_contact"
        ),
    )
    op.create_index(
        "ix_sales_conversations_agent_updated",
        "sales_conversations",
        ["agent_id", "updated_at"],
    )

    op.create_table(
        "sales_messages",
        _uuid("id", primary_key=True),
        _uuid("agent_id", sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        _uuid(
            "conversation_id",
            sa.ForeignKey("sales_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("direction", sa.String(3), nullable=False),
        sa.Column("sender", sa.String(10), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("payload", postgresql.JSON(), nullable=True),
        sa.Column("wa_message_id", sa.String(160), nullable=True, unique=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("dedupe_key", sa.String(160), nullable=True),
        _uuid("reply_to_id", nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _ts("next_attempt_at"),
        sa.Column("error_code", sa.String(40), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        _ts("received_at"),
        _ts("processing_started_at"),
        _ts("processed_at"),
        _ts("sending_started_at"),
        _ts("sent_at"),
        _ts("delivered_at"),
        _ts("read_at"),
        _ts("failed_at"),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
        sa.UniqueConstraint("conversation_id", "dedupe_key", name="uq_sales_messages_dedupe"),
    )
    op.create_index(
        "ix_sales_messages_conversation_created",
        "sales_messages",
        ["conversation_id", "created_at"],
    )
    op.create_index("ix_sales_messages_status", "sales_messages", ["direction", "status"])
    op.create_index("ix_sales_messages_agent", "sales_messages", ["agent_id"])


def downgrade() -> None:
    op.drop_table("sales_messages")
    op.drop_table("sales_conversations")
    op.drop_table("sales_contacts")
    op.drop_table("sales_settings")
    op.drop_index(
        "ix_agent_channel_settings_phone_number_id", table_name="agent_channel_settings"
    )
    op.drop_column("agent_channel_settings", "business_account_id")
    op.drop_column("agent_channel_settings", "phone_number_id")
