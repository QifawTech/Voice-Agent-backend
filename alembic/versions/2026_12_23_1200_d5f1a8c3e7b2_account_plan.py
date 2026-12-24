"""accounts: which pricing plan the account is on

The problem: a Starter customer pays for one agent, but nothing stopped it
switching on a restaurant agent, a sales assistant and a Vasool agent at once.

Adds one column:

    accounts.plan    starter | growth | pro | family | family_plus

New accounts start on Starter. Accounts that already exist are put on Pro
(no limit), so nothing that runs today is switched off by this migration; a
super admin moves them to their real plan with PUT /api/v1/accounts/{id}/plan.

Revision ID: d5f1a8c3e7b2
Revises: c3a7e1f9b2d4
Create Date: 2026-12-23 12:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "d5f1a8c3e7b2"
down_revision = "c3a7e1f9b2d4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("plan", sa.String(30), nullable=False, server_default="starter"),
    )
    op.execute("UPDATE accounts SET plan = 'pro'")


def downgrade() -> None:
    op.drop_column("accounts", "plan")
