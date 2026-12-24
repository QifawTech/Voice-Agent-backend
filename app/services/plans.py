"""
Which agents an account's plan lets it run.

The problem: a Starter customer pays ₹1,499 for one agent. Without a check, it
can switch on a restaurant agent, a sales assistant and a Vasool agent all at
once, and nobody ever needs Growth. A restaurant chain could run ten branches
on one Starter plan.

The rule (from the pricing plan, 23 Dec 2026):
    - Agents are counted in total, not by type. Two restaurant branches are two
      agents; two WhatsApp numbers are two agents.
    - Starter runs 1 agent at a time, Growth 3, Pro any number.
    - Family plans run Nudge only, one agent.
    - "Switch any time": a switched-off agent does not count. A Starter
      customer switches its agent off and another on, and the switched-off one
      keeps its setup.

Credits are a separate limit (how much the agents may do); this file only
decides how many may run at once.
"""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.agent import Agent


@dataclass(frozen=True)
class Plan:
    key: str
    label: str
    # How many agents may be switched on at once. None means no limit.
    agent_limit: int | None
    # Which agent types the plan includes. None means every type.
    agent_types: tuple[str, ...] | None = None


PLANS: dict[str, Plan] = {
    "starter": Plan("starter", "Starter", 1),
    "growth": Plan("growth", "Growth", 3),
    "pro": Plan("pro", "Pro", None),
    "family": Plan("family", "Family", 1, ("nudge",)),
    "family_plus": Plan("family_plus", "Family Plus", 1, ("nudge",)),
}

DEFAULT_PLAN = "starter"

# The plan to suggest when a customer hits its limit.
_NEXT_PLAN = {"starter": "Growth", "growth": "Pro", "family": "Starter", "family_plus": "Starter"}


class PlanLimitError(Exception):
    """Raised with a sentence the owner can read in the dashboard."""


def get_plan(key: str | None) -> Plan:
    return PLANS.get(key or DEFAULT_PLAN, PLANS[DEFAULT_PLAN])


async def active_agent_count(
    db: AsyncSession, account_id: UUID, exclude_agent_id: UUID | None = None
) -> int:
    query = (
        select(func.count())
        .select_from(Agent)
        .where(
            Agent.account_id == account_id,
            Agent.is_active.is_(True),
            Agent.deleted_at.is_(None),
        )
    )
    if exclude_agent_id is not None:
        query = query.where(Agent.id != exclude_agent_id)
    return (await db.execute(query)).scalar_one()


async def check_can_switch_on(
    db: AsyncSession,
    account_id: UUID,
    agent_type: str,
    exclude_agent_id: UUID | None = None,
) -> None:
    """
    Refuse, with a plain sentence, if switching on one more agent of this type
    would break the account's plan. `exclude_agent_id` is the agent being
    switched on, so it is not counted against itself.

    Locks the account row first, so two requests at the same moment cannot
    both see "0 running" and both switch an agent on.
    """
    account = (
        await db.execute(
            select(Account).where(Account.id == account_id).with_for_update()
        )
    ).scalar_one()
    plan = get_plan(account.plan)

    if plan.agent_types is not None and agent_type not in plan.agent_types:
        allowed = ", ".join(t.capitalize() for t in plan.agent_types)
        raise PlanLimitError(
            f"The {plan.label} plan includes {allowed} only. "
            f"Move to {_NEXT_PLAN.get(plan.key, 'a business plan')} to add a {agent_type} agent."
        )

    if plan.agent_limit is None:
        return

    running = await active_agent_count(db, account_id, exclude_agent_id)
    if running >= plan.agent_limit:
        noun = "agent" if plan.agent_limit == 1 else "agents"
        raise PlanLimitError(
            f"The {plan.label} plan runs {plan.agent_limit} {noun} at a time, and "
            f"{running} {'is' if running == 1 else 'are'} already on. Switch one off first, "
            f"or move to {_NEXT_PLAN.get(plan.key, 'a bigger plan')} to run more."
        )
