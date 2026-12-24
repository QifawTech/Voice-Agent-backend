"""sales leads, lead history, escalations, notes and takeover (phase 4)

The problem: Priya told the assistant her budget and the day she will visit.
In phase 2 that sat in a loose JSON blob on the chat. The owner could not
see who is close to buying, move a customer along their own sales steps, see
who changed what, or take the chat over and answer by hand.

Adds four tables, all scoped by agent_id and empty:

    sales_leads             one sales opportunity with one customer: details,
                            stage, owner, campaign, conversion
    sales_lead_activities   every change to a lead, append-only
    sales_escalations       questions passed to a person, until resolved;
                            the same open question is one row, not many
    sales_notes             internal notes on a chat, never sent

and nullable columns on sales_conversations:

    taken_over_at, taken_over_by   who took the chat over, and when
    lead_id                        the lead this chat's details go into

Nothing existing is renamed, dropped or rewritten. captured_details and
open_questions stay where they are. They are COPIED into leads and
escalations by app/services/sales/leads.py backfill() (run by
scripts/sales_leads_backfill.py, and again for any chat when its customer
next writes), which applies the business's own qualification rules. The
copy can run any number of times and never makes a second lead.

Revision ID: a7d3e9c1f4b8
Revises: f1c7a9e3b5d2
Create Date: 2026-12-17 16:00:00.000000
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a7d3e9c1f4b8"
down_revision = "f1c7a9e3b5d2"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
JSON = postgresql.JSON()


def _ts(name, nullable=True):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "sales_leads",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("agent_id", UUID, sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contact_id", UUID, sa.ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_id", UUID, sa.ForeignKey("sales_conversations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("title", sa.String(200), nullable=False, server_default=""),
        sa.Column("stage", sa.String(40), nullable=False),
        sa.Column("stage_kind", sa.String(10), nullable=False, server_default="open"),
        _ts("stage_changed_at", nullable=False),
        sa.Column("fields", JSON, nullable=False, server_default="{}"),
        sa.Column("suggestions", JSON, nullable=False, server_default="{}"),
        sa.Column("offering_ids", JSON, nullable=False, server_default="[]"),
        sa.Column("source", sa.String(20), nullable=False, server_default="direct"),
        sa.Column("first_campaign_id", UUID, sa.ForeignKey("sales_campaigns.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("current_campaign_id", UUID, sa.ForeignKey("sales_campaigns.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("assigned_user_id", UUID, sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_by", sa.String(10), nullable=False, server_default="auto"),
        sa.Column("previous_lead_id", UUID, sa.ForeignKey("sales_leads.id", ondelete="SET NULL"), nullable=True),
        sa.Column("is_returning", sa.Boolean, nullable=False, server_default=sa.false()),
        _ts("last_interaction_at"),
        _ts("qualified_at"),
        _ts("won_at"),
        sa.Column("won_by", UUID, sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("won_value", sa.Numeric(14, 2), nullable=True),
        sa.Column("won_note", sa.Text, nullable=False, server_default=""),
        _ts("lost_at"),
        sa.Column("lost_reason", sa.Text, nullable=False, server_default=""),
        _ts("closed_at"),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
    )
    op.create_index("ix_sales_leads_agent_stage", "sales_leads", ["agent_id", "stage_kind", "stage"])
    op.create_index("ix_sales_leads_agent_created", "sales_leads", ["agent_id", "created_at"])
    op.create_index("ix_sales_leads_contact", "sales_leads", ["agent_id", "contact_id"])
    op.create_index("uq_sales_leads_one_open_auto", "sales_leads", ["agent_id", "contact_id"], unique=True,
                    postgresql_where=sa.text("closed_at IS NULL AND created_by IN ('auto', 'backfill')"))

    op.create_table(
        "sales_lead_activities",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("agent_id", UUID, sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("lead_id", UUID, sa.ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=False),
        _ts("at", nullable=False),
        sa.Column("actor", sa.String(10), nullable=False),
        sa.Column("actor_user_id", UUID, sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("data", JSON, nullable=False, server_default="{}"),
        sa.Column("message_id", UUID, nullable=True),
    )
    op.create_index("ix_sales_lead_activities_lead", "sales_lead_activities", ["lead_id", "at"])

    op.create_table(
        "sales_escalations",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("agent_id", UUID, sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_id", UUID, sa.ForeignKey("sales_conversations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("lead_id", UUID, sa.ForeignKey("sales_leads.id", ondelete="SET NULL"), nullable=True),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("reason_code", sa.String(30), nullable=False, server_default="other"),
        sa.Column("reason", sa.Text, nullable=False, server_default=""),
        sa.Column("dedupe_key", sa.String(80), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="open"),
        sa.Column("times_raised", sa.Integer, nullable=False, server_default="1"),
        sa.Column("message_id", UUID, nullable=True),
        _ts("first_raised_at", nullable=False),
        _ts("last_raised_at", nullable=False),
        sa.Column("notify_status", sa.String(12), nullable=False, server_default="pending"),
        _ts("notified_at"),
        sa.Column("notify_error", sa.Text, nullable=False, server_default=""),
        _ts("resolved_at"),
        sa.Column("resolved_by", UUID, sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("resolved_by_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("resolution_note", sa.Text, nullable=False, server_default=""),
    )
    op.create_index("ix_sales_escalations_agent", "sales_escalations", ["agent_id", "status", "last_raised_at"])
    op.create_index("uq_sales_escalations_open", "sales_escalations", ["conversation_id", "dedupe_key"],
                    unique=True, postgresql_where=sa.text("status = 'open'"))

    op.create_table(
        "sales_notes",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("agent_id", UUID, sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_id", UUID, sa.ForeignKey("sales_conversations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("lead_id", UUID, sa.ForeignKey("sales_leads.id", ondelete="SET NULL"), nullable=True),
        sa.Column("author_user_id", UUID, sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("author_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("body", sa.Text, nullable=False),
        _ts("created_at", nullable=False),
    )
    op.create_index("ix_sales_notes_conversation", "sales_notes", ["conversation_id", "created_at"])

    op.add_column("sales_conversations", _ts("taken_over_at"))
    op.add_column("sales_conversations", sa.Column("taken_over_by", UUID, nullable=True))
    op.create_foreign_key("fk_sales_conversations_taken_over_by", "sales_conversations", "admin_users",
                          ["taken_over_by"], ["id"], ondelete="SET NULL")
    op.add_column("sales_conversations", sa.Column("lead_id", UUID, nullable=True))
    op.create_foreign_key("fk_sales_conversations_lead", "sales_conversations", "sales_leads",
                          ["lead_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("fk_sales_conversations_lead", "sales_conversations", type_="foreignkey")
    op.drop_column("sales_conversations", "lead_id")
    op.drop_constraint("fk_sales_conversations_taken_over_by", "sales_conversations", type_="foreignkey")
    op.drop_column("sales_conversations", "taken_over_by")
    op.drop_column("sales_conversations", "taken_over_at")
    op.drop_index("ix_sales_notes_conversation", table_name="sales_notes")
    op.drop_table("sales_notes")
    op.drop_index("uq_sales_escalations_open", table_name="sales_escalations")
    op.drop_index("ix_sales_escalations_agent", table_name="sales_escalations")
    op.drop_table("sales_escalations")
    op.drop_index("ix_sales_lead_activities_lead", table_name="sales_lead_activities")
    op.drop_table("sales_lead_activities")
    op.drop_index("uq_sales_leads_one_open_auto", table_name="sales_leads")
    op.drop_index("ix_sales_leads_contact", table_name="sales_leads")
    op.drop_index("ix_sales_leads_agent_created", table_name="sales_leads")
    op.drop_index("ix_sales_leads_agent_stage", table_name="sales_leads")
    op.drop_table("sales_leads")
