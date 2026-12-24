"""
Sales Assistant — one WhatsApp number, one sales agent.

The problem: Amma's clinic sends her tablet reminders from its number and now
wants a sales assistant on the same number. Amma types "ok". Is that an answer
to the reminder or a sales enquiry? Any guess is sometimes wrong, and a wrong
guess on a medicine reminder is worse than a missed sale.

So saving WhatsApp details is refused when it would put a sales agent and any
other agent on the same number, or the same number under two accounts. The
check runs when the owner saves, so the problem is a sentence on the Channel
config page today rather than a misrouted message next week.

Reminder agents may still share a number with each other, as they do today.
"""

from __future__ import annotations

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.agent import Agent
from app.models.channel_setting import ChannelSetting


async def number_conflict(db: AsyncSession, agent: Agent, phone_number_id: str | None) -> str | None:
    """Why this agent may not use this number, or None if it may."""
    if not phone_number_id:
        return None

    # Two owners saving the same number at the same moment would each check
    # before the other had written, and both would pass. This lock, keyed on
    # the number and held until the save commits or rolls back, makes the
    # second save wait and then see the first.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"whatsapp-number:{phone_number_id}"},
    )

    if agent.type == "sales" and phone_number_id == get_settings().WHATSAPP_PHONE_NUMBER_ID:
        return (
            "That is the platform's shared WhatsApp number. A sales assistant "
            "must answer from the business's own number."
        )

    others = (
        await db.execute(
            select(Agent)
            .join(ChannelSetting, ChannelSetting.agent_id == Agent.id)
            .where(
                ChannelSetting.channel == "whatsapp",
                ChannelSetting.is_enabled.is_(True),
                ChannelSetting.phone_number_id == phone_number_id,
                Agent.id != agent.id,
                Agent.deleted_at.is_(None),
            )
        )
    ).scalars().all()

    for other in others:
        if other.account_id != agent.account_id and (agent.type == "sales" or other.type == "sales"):
            # Never name another account's agent: that would tell this owner
            # something about a different business.
            return "This WhatsApp number is already connected to another account."
    if agent.type == "sales" and others:
        return (
            f"This WhatsApp number is already used by '{others[0].name}'. A sales "
            "assistant needs a number of its own, so a customer's message is "
            "never mistaken for a reminder reply."
        )
    sales = [o for o in others if o.type == "sales"]
    if sales:
        return (
            f"This WhatsApp number belongs to the sales assistant '{sales[0].name}'. "
            "Use a different number here, so a reminder reply is never mistaken "
            "for a sales enquiry."
        )
    return None
