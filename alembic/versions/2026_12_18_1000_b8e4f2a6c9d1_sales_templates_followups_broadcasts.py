"""sales templates, marketing consent, follow-ups and broadcasts (phase 5)

The problem: Priya asked about a silk saree and went quiet. Nothing reminded
her. The shop could not tell its customers about the Pongal sale safely. And
after 24 hours of silence WhatsApp only allows a message Meta approved in
advance, which the Sales Assistant could not send at all.

Adds six tables, all scoped by agent_id and empty:

    sales_templates              how one business fills a Meta-approved
                                 template (which value goes in each variable,
                                 what each button does)
    sales_consent_events         every marketing yes and no, append-only
    sales_followup_rules         "if X, wait Y, then send Z", set by the owner
    sales_followups              each planned follow-up and what happened to it
    sales_broadcasts             one announcement to many customers
    sales_broadcast_recipients   one row per customer per broadcast

and nullable columns:

    sales_conversations.promotions_paused_at    set at takeover; promotions
                                                stay off until a person
                                                turns them back on
    whatsapp_template_statuses.components       Meta's full template parts
    whatsapp_template_statuses.parameter_format positional or named

Nothing existing is renamed, dropped or rewritten. These tables are separate
from the reminder engine's occurrences on purpose.

Revision ID: b8e4f2a6c9d1
Revises: a7d3e9c1f4b8
Create Date: 2026-12-18 10:00:00.000000
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b8e4f2a6c9d1"
down_revision = "a7d3e9c1f4b8"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
NOW = sa.text("now()")


def _agent():
    return sa.Column("agent_id", UUID, sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)


def _stamps():
    return [sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW)]


def upgrade() -> None:
    op.add_column("sales_conversations", sa.Column("promotions_paused_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("whatsapp_template_statuses", sa.Column("components", sa.JSON(), nullable=True))
    op.add_column("whatsapp_template_statuses", sa.Column("parameter_format", sa.String(12), nullable=True))

    op.create_table(
        "sales_templates",
        sa.Column("id", UUID, primary_key=True),
        _agent(),
        sa.Column("name", sa.String(512), nullable=False),
        sa.Column("language", sa.String(15), nullable=False),
        sa.Column("variables", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("button_actions", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        *_stamps(),
        sa.UniqueConstraint("agent_id", "name", "language", name="uq_sales_templates_agent_name_lang"),
    )
    op.create_index("ix_sales_templates_agent_id", "sales_templates", ["agent_id"])

    op.create_table(
        "sales_consent_events",
        sa.Column("id", UUID, primary_key=True),
        _agent(),
        sa.Column("contact_id", UUID, sa.ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purpose", sa.String(20), nullable=False, server_default="marketing"),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False, server_default=""),
        sa.Column("evidence", sa.Text(), nullable=False, server_default=""),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("message_id", UUID, nullable=True),
        sa.Column("by_user_id", UUID, sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("by_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
    )
    op.create_index("ix_sales_consent_events_agent_id", "sales_consent_events", ["agent_id"])
    op.create_index("ix_sales_consent_events_contact", "sales_consent_events", ["contact_id", "at"])

    op.create_table(
        "sales_followup_rules",
        sa.Column("id", UUID, primary_key=True),
        _agent(),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("trigger", sa.String(20), nullable=False),
        sa.Column("delay_minutes", sa.Integer(), nullable=False, server_default="1440"),
        sa.Column("date_field", sa.String(40), nullable=False, server_default=""),
        sa.Column("at_time", sa.String(5), nullable=False, server_default="10:00"),
        sa.Column("stages", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("campaign_ids", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("purpose", sa.String(10), nullable=False, server_default="service"),
        sa.Column("saved_message_id", UUID, sa.ForeignKey("sales_saved_messages.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("template_id", UUID, sa.ForeignKey("sales_templates.id", ondelete="SET NULL"), nullable=True),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("cancel_on_reply", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("quiet_start", sa.String(5), nullable=False, server_default="21:00"),
        sa.Column("quiet_end", sa.String(5), nullable=False, server_default="09:00"),
        *_stamps(),
    )
    op.create_index("ix_sales_followup_rules_agent_id", "sales_followup_rules", ["agent_id"])

    op.create_table(
        "sales_followups",
        sa.Column("id", UUID, primary_key=True),
        _agent(),
        sa.Column("rule_id", UUID, sa.ForeignKey("sales_followup_rules.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_id", UUID, sa.ForeignKey("sales_conversations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("lead_id", UUID, sa.ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=True),
        sa.Column("contact_id", UUID, sa.ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("anchor", sa.String(80), nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="scheduled"),
        sa.Column("claim_token", UUID, nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("kind", sa.String(10), nullable=True),
        sa.Column("message_id", UUID, sa.ForeignKey("sales_messages.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reason_code", sa.String(30), nullable=False, server_default=""),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("replied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        *_stamps(),
        sa.UniqueConstraint("idempotency_key", name="uq_sales_followups_key"),
    )
    op.create_index("ix_sales_followups_agent_id", "sales_followups", ["agent_id"])
    op.create_index("ix_sales_followups_due", "sales_followups", ["status", "due_at"])
    op.create_index("ix_sales_followups_conversation", "sales_followups", ["conversation_id", "status"])

    op.create_table(
        "sales_broadcasts",
        sa.Column("id", UUID, primary_key=True),
        _agent(),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("template_id", UUID, sa.ForeignKey("sales_templates.id", ondelete="SET NULL"), nullable=True),
        sa.Column("audience", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("variables", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("status", sa.String(10), nullable=False, server_default="draft"),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("per_minute", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("confirmed_by", UUID, sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("confirmed_by_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_recipients", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        *_stamps(),
    )
    op.create_index("ix_sales_broadcasts_agent_id", "sales_broadcasts", ["agent_id"])
    op.create_index("ix_sales_broadcasts_due", "sales_broadcasts", ["status", "scheduled_at"])

    op.create_table(
        "sales_broadcast_recipients",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("broadcast_id", UUID, sa.ForeignKey("sales_broadcasts.id", ondelete="CASCADE"), nullable=False),
        _agent(),
        sa.Column("contact_id", UUID, sa.ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_id", UUID, sa.ForeignKey("sales_conversations.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("status", sa.String(10), nullable=False, server_default="pending"),
        sa.Column("reason_code", sa.String(30), nullable=False, server_default=""),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("claim_token", UUID, nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("message_id", UUID, sa.ForeignKey("sales_messages.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("replied_at", sa.DateTime(timezone=True), nullable=True),
        *_stamps(),
        sa.UniqueConstraint("broadcast_id", "contact_id", name="uq_sales_broadcast_recipient"),
    )
    op.create_index("ix_sales_broadcast_recipients_agent_id", "sales_broadcast_recipients", ["agent_id"])
    op.create_index("ix_sales_broadcast_recipients_status", "sales_broadcast_recipients", ["broadcast_id", "status"])


def downgrade() -> None:
    op.drop_table("sales_broadcast_recipients")
    op.drop_table("sales_broadcasts")
    op.drop_table("sales_followups")
    op.drop_table("sales_followup_rules")
    op.drop_table("sales_consent_events")
    op.drop_table("sales_templates")
    op.drop_column("whatsapp_template_statuses", "parameter_format")
    op.drop_column("whatsapp_template_statuses", "components")
    op.drop_column("sales_conversations", "promotions_paused_at")
