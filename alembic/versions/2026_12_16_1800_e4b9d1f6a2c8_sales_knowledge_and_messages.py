"""sales knowledge, offers, media and saved messages (phase 2)

The problem: Priya asks "any silk saree under 5000?" and the assistant has
nothing true to answer from. It needs what the business sells, at what price,
under which offer, the business's own answers to common questions, the photos
and PDFs it can send, and the messages and buttons the owner wrote.

Adds five tables, all scoped by agent_id and empty:

    sales_offerings        anything sold: product, flat, course, plan, package
    sales_knowledge        FAQs, policies, business information
    sales_offers           discounts, with dates
    sales_media            uploaded images and PDFs (the file lives in storage)
    sales_saved_messages   the owner's fixed messages and reply buttons

and three nullable columns on sales_conversations: a short summary of older
messages, the details captured so far (temporary, until lead management in
phase 4), and the questions waiting for the owner.

Search uses Postgres full-text search with the 'simple' configuration, so
Tamil, Hindi and English words are all matched as typed, with no stemming
that only knows English.

Nothing existing is altered, renamed or dropped.

Revision ID: e4b9d1f6a2c8
Revises: d8f1a3c5e7b9
Create Date: 2026-12-16 18:00:00.000000
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e4b9d1f6a2c8"
down_revision = "d8f1a3c5e7b9"
branch_labels = None
depends_on = None


def _uuid(name: str, *args, **kw):
    return sa.Column(name, postgresql.UUID(as_uuid=True), *args, **kw)


def _ts(name: str, nullable: bool = True):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _agent():
    return _uuid("agent_id", sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)


def _search():
    # Filled by the application from the row's words; the vector follows it.
    return [
        sa.Column("search_text", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "search",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('simple', search_text)", persisted=True),
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "sales_offerings",
        _uuid("id", primary_key=True),
        _agent(),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("code", sa.String(80), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("category", sa.String(120), nullable=False, server_default=""),
        sa.Column("price", sa.Numeric(14, 2), nullable=True),
        sa.Column("currency", sa.String(3), nullable=False, server_default="INR"),
        sa.Column("price_unit", sa.String(40), nullable=False, server_default=""),
        sa.Column("stock_qty", sa.Integer(), nullable=True),
        sa.Column("is_available", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("attributes", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("link", sa.String(500), nullable=False, server_default=""),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        *_search(),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
        sa.UniqueConstraint("agent_id", "code", name="uq_sales_offerings_agent_code"),
    )
    op.create_index("ix_sales_offerings_agent", "sales_offerings", ["agent_id", "is_active"])
    op.create_index("ix_sales_offerings_search", "sales_offerings", ["search"], postgresql_using="gin")

    op.create_table(
        "sales_knowledge",
        _uuid("id", primary_key=True),
        _agent(),
        sa.Column("kind", sa.String(30), nullable=False, server_default="faq"),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        *_search(),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
    )
    op.create_index("ix_sales_knowledge_agent", "sales_knowledge", ["agent_id", "is_active"])
    op.create_index("ix_sales_knowledge_search", "sales_knowledge", ["search"], postgresql_using="gin")

    op.create_table(
        "sales_offers",
        _uuid("id", primary_key=True),
        _agent(),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("discount_type", sa.String(20), nullable=False),
        sa.Column("value", sa.Numeric(14, 2), nullable=False),
        sa.Column("applies_to", sa.JSON(), nullable=False, server_default="{}"),
        _ts("starts_at"),
        _ts("ends_at"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
    )
    op.create_index("ix_sales_offers_agent", "sales_offers", ["agent_id", "is_active"])

    op.create_table(
        "sales_media",
        _uuid("id", primary_key=True),
        _agent(),
        _uuid("offering_id", sa.ForeignKey("sales_offerings.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_key", sa.String(400), nullable=False),
        sa.Column("meta_media_id", sa.String(100), nullable=True),
        sa.Column("meta_phone_number_id", sa.String(64), nullable=True),
        _ts("meta_media_expires_at"),
        _ts("created_at", nullable=False),
    )
    op.create_index("ix_sales_media_agent", "sales_media", ["agent_id"])
    op.create_index("ix_sales_media_offering", "sales_media", ["offering_id"])

    op.create_table(
        "sales_saved_messages",
        _uuid("id", primary_key=True),
        _agent(),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        _uuid("media_id", sa.ForeignKey("sales_media.id", ondelete="SET NULL"), nullable=True),
        sa.Column("link_url", sa.String(500), nullable=False, server_default=""),
        sa.Column("buttons", sa.JSON(), nullable=False, server_default="[]"),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
        sa.UniqueConstraint("agent_id", "name", name="uq_sales_saved_messages_agent_name"),
    )

    op.add_column("sales_conversations", sa.Column("summary", sa.Text(), nullable=True))
    op.add_column("sales_conversations", sa.Column("captured_details", sa.JSON(), nullable=True))
    op.add_column("sales_conversations", sa.Column("open_questions", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("sales_conversations", "open_questions")
    op.drop_column("sales_conversations", "captured_details")
    op.drop_column("sales_conversations", "summary")
    op.drop_table("sales_saved_messages")
    op.drop_table("sales_media")
    op.drop_table("sales_offers")
    op.drop_table("sales_knowledge")
    op.drop_table("sales_offerings")
