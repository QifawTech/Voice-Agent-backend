"""sales: confirmed broadcast audience, honest reply matching, rule start time (phase 6)

The problems:

1. The owner confirmed "400 customers" for the Pongal broadcast. Only the
   number was remembered. If one customer said STOP and a new one said yes in
   between, the number was still 400 but it was a different 400.
2. One "yes" from Priya was counted as the answer to every follow-up and
   broadcast she had been sent that week.
3. Switching a "no reply for a day" rule on messaged everyone who had gone
   quiet months ago, at once.
4. A visit the customer only asked for could be reminded as if it were
   agreed.

Adds nullable (or defaulted) columns only. Nothing is renamed or dropped:

    sales_broadcasts.preview              what the owner was last shown: the exact
                                          people, and a fingerprint of the content
    sales_broadcasts.confirmed_content    the fingerprint they confirmed
    sales_broadcasts.confirmed_snapshot   the template and settings confirmed, readable
    sales_broadcast_recipients.reply_match, reply_message_id, unsubscribed_at
    sales_followups.reply_match, reply_message_id
    sales_followup_rules.active_since     silence before this moment is not chased
    sales_followup_rules.confirmed_date_only

Existing rows: replies already recorded were matched by time only, so they are
marked "inferred". Rules already on count as switched on when last saved.

Revision ID: c3a7e1f9b2d4
Revises: b8e4f2a6c9d1
Create Date: 2026-12-21 12:00:00.000000
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c3a7e1f9b2d4"
down_revision = "b8e4f2a6c9d1"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("sales_broadcasts", sa.Column("preview", sa.JSON(), nullable=True))
    op.add_column("sales_broadcasts", sa.Column("confirmed_content", sa.String(64), nullable=True))
    op.add_column("sales_broadcasts", sa.Column("confirmed_snapshot", sa.JSON(), nullable=True))

    for table in ("sales_broadcast_recipients", "sales_followups"):
        op.add_column(table, sa.Column("reply_match", sa.String(10), nullable=True))
        op.add_column(table, sa.Column(
            "reply_message_id", UUID, sa.ForeignKey("sales_messages.id", ondelete="SET NULL",
                                                    name=f"fk_{table}_reply_message"), nullable=True))
        op.execute(f"UPDATE {table} SET reply_match = 'inferred' WHERE replied_at IS NOT NULL")
    op.add_column("sales_broadcast_recipients", sa.Column("unsubscribed_at", TS, nullable=True))

    op.add_column("sales_followup_rules", sa.Column("active_since", TS, nullable=True))
    op.add_column("sales_followup_rules", sa.Column("confirmed_date_only", sa.Boolean(), nullable=False,
                                                    server_default=sa.true()))
    op.execute("UPDATE sales_followup_rules SET active_since = updated_at WHERE enabled")


def downgrade() -> None:
    op.drop_column("sales_followup_rules", "confirmed_date_only")
    op.drop_column("sales_followup_rules", "active_since")
    op.drop_column("sales_broadcast_recipients", "unsubscribed_at")
    for table in ("sales_followups", "sales_broadcast_recipients"):
        op.drop_column(table, "reply_message_id")
        op.drop_column(table, "reply_match")
    op.drop_column("sales_broadcasts", "confirmed_snapshot")
    op.drop_column("sales_broadcasts", "confirmed_content")
    op.drop_column("sales_broadcasts", "preview")
