"""
Voice Agent Platform — Deleting an Agent

The problem: an owner sets up an agent by mistake, or stops needing one, and
has no way to make it go away. It stays in the switcher, and — worse — a
reminders agent keeps ringing Amma every night at 21:00 until someone edits the
database.

What "delete" does here, and why it is not a plain row delete
--------------------------------------------------------------
Removing the `agents` row would cascade through people, reminders,
occurrences, deliveries, customers and invoices. That erases the answer to
"was she reminded on the 9th?" and "did Kumar pay in October?" — records an
owner may need in a dispute long after the agent is gone. So deleting:

    1. marks the agent deleted and switched off, so every list hides it, every
       route refuses it, and the tick, the nightly top-up and Vasool billing
       all skip it (they already filter on is_active);
    2. cancels every occurrence still waiting to go out, with a reason. This is
       the step that actually stops the 21:00 call: a row already "sent" would
       otherwise still be escalated to the next rung;
    3. erases the agent's saved WhatsApp, email and calling details. A deleted
       agent will never send again, so there is no reason to keep its
       passwords and tokens, even encrypted. If it had its own phone line, the
       caller removes that from the call server after committing;
    4. renames the slug, so the owner can create a new agent with the same
       name straight away instead of hitting "slug already taken".

History — sent, done, missed and paid — is left exactly as it was.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.channel_setting import ChannelSetting
from app.models.occurrence import Occurrence
from app.models.reminder import Reminder
from app.services.phone_lines import managed_trunk

# Statuses that still mean "something will be sent". Everything else is history.
_STILL_GOING_OUT = ("scheduled", "claimed", "sent")

CANCEL_REASON = "The agent was deleted, so nothing more is sent for this."


@dataclass(frozen=True)
class RetirementResult:
    cancelled: int
    settings_erased: int
    # The agent's own phone lines on the call server. The caller removes them
    # after committing, through phone_lines.unregister — never before, so a
    # failed commit cannot leave a live agent with no line.
    lines_to_remove: tuple[str, ...] = ()


def retired_slug(agent: Agent) -> str:
    """A slug that frees the original and can never collide with another."""
    suffix = f"--deleted-{agent.id.hex[:8]}"
    return agent.slug[: 100 - len(suffix)] + suffix


async def retire_agent(
    session: AsyncSession, agent: Agent, *, now: datetime
) -> RetirementResult:
    """Delete an agent the safe way. The caller commits."""
    reminder_ids = select(Reminder.id).where(Reminder.agent_id == agent.id)

    cancelled = await session.execute(
        update(Occurrence)
        .where(
            Occurrence.reminder_id.in_(reminder_ids),
            Occurrence.status.in_(_STILL_GOING_OUT),
        )
        .values(
            status="cancelled",
            outcome_reason=CANCEL_REASON,
            next_attempt_at=None,
            claimed_at=None,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )

    call_rows = await session.execute(
        select(ChannelSetting).where(
            ChannelSetting.agent_id == agent.id, ChannelSetting.channel == "call"
        )
    )
    lines = tuple(
        trunk
        for trunk in (managed_trunk(row) for row in call_rows.scalars().all())
        if trunk
    )

    erased = await session.execute(
        delete(ChannelSetting)
        .where(ChannelSetting.agent_id == agent.id)
        .execution_options(synchronize_session=False)
    )

    agent.is_active = False
    agent.deleted_at = now
    agent.slug = retired_slug(agent)
    agent.updated_at = now

    return RetirementResult(
        cancelled=cancelled.rowcount or 0,
        settings_erased=erased.rowcount or 0,
        lines_to_remove=lines,
    )
