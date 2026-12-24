"""sales campaigns, campaign touches and attention events (phase 3)

The problem: a shop runs an Instagram ad, a poster and a website button, and
every customer lands in the same WhatsApp chat. The owner cannot tell which
one brought whom, cannot greet ad customers with the ad's own offer, and
cannot see which campaign worked.

Adds three tables, all scoped by agent_id and empty:

    sales_campaigns          a named entry door with a code ("DIW25")
    sales_campaign_touches   each customer message that came through one,
                             unique per message, so a redelivered webhook
                             cannot count twice
    sales_attention_events   each time a chat was handed to a person, with
                             the campaign it happened in

and nullable columns on existing tables:

    sales_contacts       acquisition_source, acquisition_campaign_id, acquired_at
                         (how the customer first arrived; written once)
    sales_conversations  campaign_id, campaign_entered_at (the current visit)
    sales_messages       campaign_id (the campaign a customer message came in)
    sales_offers         campaign_only, default false: every existing offer
                         keeps applying to everyone, exactly as before

Nothing existing is renamed, dropped or rewritten.

Revision ID: f1c7a9e3b5d2
Revises: e4b9d1f6a2c8
Create Date: 2026-12-17 12:00:00.000000
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f1c7a9e3b5d2"
down_revision = "e4b9d1f6a2c8"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)


def _now():
    return sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "sales_campaigns",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("agent_id", UUID, sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("code", sa.String(20), nullable=False),
        sa.Column("objective", sa.String(40), nullable=False),
        sa.Column("source", sa.String(40), nullable=False, server_default="other"),
        sa.Column("source_detail", sa.String(300), nullable=False, server_default=""),
        sa.Column("ad_ids", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("prefilled_message", sa.String(500), nullable=False),
        sa.Column("welcome_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("welcome_saved_message_id", UUID,
                  sa.ForeignKey("sales_saved_messages.id", ondelete="SET NULL"), nullable=True),
        sa.Column("offering_ids", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("offer_ids", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("ai_instructions", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=_now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=_now()),
        sa.UniqueConstraint("agent_id", "code", name="uq_sales_campaigns_agent_code"),
    )
    op.create_index("ix_sales_campaigns_agent", "sales_campaigns", ["agent_id", "is_active"])

    op.create_table(
        "sales_campaign_touches",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("agent_id", UUID, sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("campaign_id", UUID, sa.ForeignKey("sales_campaigns.id"), nullable=False),
        sa.Column("conversation_id", UUID, sa.ForeignKey("sales_conversations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("contact_id", UUID, sa.ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message_id", UUID, sa.ForeignKey("sales_messages.id", ondelete="CASCADE"), nullable=False,
                  unique=True),
        sa.Column("method", sa.String(20), nullable=False),
        sa.Column("matched", sa.String(160), nullable=False),
        sa.Column("campaign_state", sa.String(20), nullable=False),
        sa.Column("counts_as_enquiry", sa.Boolean(), nullable=False),
        sa.Column("contact_was_new", sa.Boolean(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sales_campaign_touches_campaign", "sales_campaign_touches",
                    ["agent_id", "campaign_id", "at"])

    op.create_table(
        "sales_attention_events",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("agent_id", UUID, sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_id", UUID, sa.ForeignKey("sales_conversations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("campaign_id", UUID, sa.ForeignKey("sales_campaigns.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sales_attention_events_agent", "sales_attention_events",
                    ["agent_id", "campaign_id", "at"])

    op.add_column("sales_contacts", sa.Column("acquisition_source", sa.String(20), nullable=True))
    op.add_column("sales_contacts", sa.Column(
        "acquisition_campaign_id", UUID,
        sa.ForeignKey("sales_campaigns.id", ondelete="SET NULL", name="fk_sales_contacts_acquisition_campaign"),
        nullable=True))
    op.add_column("sales_contacts", sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column("sales_conversations", sa.Column(
        "campaign_id", UUID,
        sa.ForeignKey("sales_campaigns.id", ondelete="SET NULL", name="fk_sales_conversations_campaign"),
        nullable=True))
    op.add_column("sales_conversations",
                  sa.Column("campaign_entered_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column("sales_messages", sa.Column(
        "campaign_id", UUID,
        sa.ForeignKey("sales_campaigns.id", ondelete="SET NULL", name="fk_sales_messages_campaign"),
        nullable=True))
    op.create_index("ix_sales_messages_campaign", "sales_messages", ["agent_id", "campaign_id"])

    op.add_column("sales_offers", sa.Column("campaign_only", sa.Boolean(), nullable=False,
                                            server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("sales_offers", "campaign_only")
    op.drop_index("ix_sales_messages_campaign", table_name="sales_messages")
    op.drop_column("sales_messages", "campaign_id")
    op.drop_column("sales_conversations", "campaign_entered_at")
    op.drop_column("sales_conversations", "campaign_id")
    op.drop_column("sales_contacts", "acquired_at")
    op.drop_column("sales_contacts", "acquisition_campaign_id")
    op.drop_column("sales_contacts", "acquisition_source")
    op.drop_index("ix_sales_attention_events_agent", table_name="sales_attention_events")
    op.drop_table("sales_attention_events")
    op.drop_index("ix_sales_campaign_touches_campaign", table_name="sales_campaign_touches")
    op.drop_table("sales_campaign_touches")
    op.drop_index("ix_sales_campaigns_agent", table_name="sales_campaigns")
    op.drop_table("sales_campaigns")
