"""add vasool tables

Vasool's three tables, plus the two columns that let one occurrence carry its
own chase step's channels and tone.

Hand-corrected after autogenerate, which wanted to do two destructive things
it had no business doing:

  * drop `mock_orders`, which belongs to the stand-in restaurant API and has
    no SQLAlchemy model here, so autogenerate concluded it was abandoned.
  * drop `ix_reminders_live`, the partial index added in a7d3f1b86c42.
    Autogenerate does not read partial indexes properly and offers to drop
    every one it meets. Dropping it would quietly slow every tick.

Both were removed. The lesson is in the file rather than in anyone's memory
because the next autogenerate will suggest both again.

Revision ID: b3736ee0b65d
Revises: a7d3f1b86c42
Create Date: 2026-11-18 07:23:31.670638+00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b3736ee0b65d'
down_revision: Union[str, None] = 'a7d3f1b86c42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('chase_policies',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('agent_id', sa.UUID(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('steps', sa.JSON(), nullable=False),
    sa.Column('stop_after_days', sa.Integer(), nullable=False),
    sa.Column('is_default', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_chase_policies_agent_id', 'chase_policies', ['agent_id'], unique=False)
    op.create_table('customers',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('agent_id', sa.UUID(), nullable=False),
    sa.Column('person_id', sa.UUID(), nullable=False),
    sa.Column('billing_amount', sa.Numeric(precision=12, scale=2), nullable=True),
    sa.Column('billing_day', sa.Integer(), nullable=True),
    sa.Column('billing_label', sa.String(length=255), nullable=True),
    sa.Column('last_billed_month', sa.Date(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['person_id'], ['people.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('person_id', name='uq_customers_person')
    )
    op.create_index('ix_customers_agent_id', 'customers', ['agent_id'], unique=False)
    op.create_index('ix_customers_archived_at', 'customers', ['archived_at'], unique=False)
    op.create_index('ix_customers_billing_day', 'customers', ['billing_day'], unique=False)
    op.create_table('invoices',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('agent_id', sa.UUID(), nullable=False),
    sa.Column('customer_id', sa.UUID(), nullable=False),
    sa.Column('number', sa.String(length=64), nullable=False),
    sa.Column('description', sa.String(length=255), nullable=True),
    sa.Column('amount', sa.Numeric(precision=12, scale=2), nullable=False),
    sa.Column('issued_on', sa.Date(), nullable=False),
    sa.Column('due_on', sa.Date(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('paid_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('paid_amount', sa.Numeric(precision=12, scale=2), nullable=True),
    sa.Column('payment_ref', sa.String(length=255), nullable=True),
    sa.Column('customer_says_paid_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('payment_link_url', sa.Text(), nullable=True),
    sa.Column('payment_order_id', sa.String(length=255), nullable=True),
    sa.Column('reminder_id', sa.UUID(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['customer_id'], ['customers.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['reminder_id'], ['reminders.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('agent_id', 'number', name='uq_invoices_agent_number')
    )
    op.create_index('ix_invoices_agent_status', 'invoices', ['agent_id', 'status'], unique=False)
    op.create_index('ix_invoices_customer_id', 'invoices', ['customer_id'], unique=False)
    op.create_index('ix_invoices_due_on', 'invoices', ['due_on'], unique=False)
    op.add_column('occurrences', sa.Column('channel_ladder', sa.JSON(), nullable=True))
    op.add_column('occurrences', sa.Column('tone', sa.String(length=20), nullable=True))


def downgrade() -> None:
    op.drop_column('occurrences', 'tone')
    op.drop_column('occurrences', 'channel_ladder')
    op.drop_index('ix_invoices_due_on', table_name='invoices')
    op.drop_index('ix_invoices_customer_id', table_name='invoices')
    op.drop_index('ix_invoices_agent_status', table_name='invoices')
    op.drop_table('invoices')
    op.drop_index('ix_customers_billing_day', table_name='customers')
    op.drop_index('ix_customers_archived_at', table_name='customers')
    op.drop_index('ix_customers_agent_id', table_name='customers')
    op.drop_table('customers')
    op.drop_index('ix_chase_policies_agent_id', table_name='chase_policies')
    op.drop_table('chase_policies')
