"""
Sales Assistant — telling the owner a question is waiting.

The problem: Priya asks "can you deliver to Madurai by Friday?" at 10pm. The
assistant does not know, says the team will check, and flags the chat. If the
owner only sees that when they next open the dashboard, Priya waits a day.
But if every repeat of the same question sends another email, the owner
learns to ignore them.

So: one email per NEW open question. The same unresolved question asked
again is the same escalation (leads.escalate), which is never "pending"
again. Each escalation is claimed (pending -> sending) and committed BEFORE
the email is tried, like outbound WhatsApp messages: a crash can lose one
email, never send two.

Off unless the owner turns it on in Settings, and never for Test chat.
Uses the agent's own mailbox from Channel config, else the platform's.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select, update

from app.logger import get_logger
from app.models.agent import Agent
from app.models.sales import SalesContact, SalesConversation, SalesEscalation, SalesSettings
from app.services.sales.config import read_config

logger = get_logger(__name__)


class EmailNotifier:
    """The real one: the existing EmailChannel's plain-address send."""

    async def send(self, *, agent, to: str, subject: str, body: str) -> tuple[bool, str]:
        from app.services.channel_settings import resolve
        from app.services.channels.email import EmailChannel
        from app.services.message_builder import Message

        resolved = resolve("email", agent)
        if not resolved.ready:
            return False, resolved.reason or "Email is not set up."
        result = await EmailChannel().send_plain(to_address=to, message=Message(subject=subject, body=body),
                                                 smtp=resolved.settings)
        return result.status == "sent", getattr(result, "error", None) or ""


class RecordingNotifier:
    """For tests and local runs: remembers what would have been sent."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, *, agent, to: str, subject: str, body: str) -> tuple[bool, str]:
        self.sent.append({"to": to, "subject": subject, "body": body})
        return True, ""


def message_for(business: str, customer: str, esc: SalesEscalation) -> tuple[str, str]:
    subject = f"{business or 'Your business'}: a customer is waiting for an answer"
    lines = [
        f"{customer} asked something the assistant could not answer.",
        "",
        f"Question: {esc.question}",
        f"Why it came to you: {esc.reason or esc.reason_code}",
        "",
        "Open the Conversations page in your dashboard to reply or mark it resolved.",
    ]
    return subject, "\n".join(lines)


async def pending(session_factory, conversation_id, notifier, *, now: datetime) -> list[str]:
    """Notify about this chat's new open questions. Returns the escalation ids emailed."""
    async with session_factory() as db:
        conversation = await db.get(SalesConversation, conversation_id)
        if conversation is None:
            return []
        contact = await db.get(SalesContact, conversation.contact_id)
        settings_row = await db.get(SalesSettings, conversation.agent_id)
        cfg = read_config(settings_row.config if settings_row else None)
        simulated = conversation.is_simulated or (contact is not None and contact.is_simulated)
        skip = None
        if simulated:
            skip = "test_chat"
        elif not cfg.notify_on_escalation or not cfg.notify_email:
            skip = "off"
        claimed = (
            await db.execute(
                update(SalesEscalation)
                .where(SalesEscalation.conversation_id == conversation_id,
                       SalesEscalation.agent_id == conversation.agent_id,
                       SalesEscalation.status == "open", SalesEscalation.notify_status == "pending")
                .values(notify_status=skip or "sending")
                .returning(SalesEscalation.id)
            )
        ).scalars().all()
        await db.commit()
        if skip or not claimed:
            return []
        agent = await db.get(Agent, conversation.agent_id)
        rows = (await db.execute(select(SalesEscalation).where(SalesEscalation.id.in_(claimed)))).scalars().all()
        customer = (contact.profile_name if contact else None) or "A customer"
        to = cfg.notify_email
        business = cfg.business.name

    sent: list[str] = []
    for esc in rows:
        subject, body = message_for(business, customer, esc)
        try:
            ok, error = await notifier.send(agent=agent, to=to, subject=subject, body=body)
        except Exception as exc:  # noqa: BLE001 — a mail failure must not stop the chat
            ok, error = False, type(exc).__name__
        async with session_factory() as db:
            await db.execute(
                update(SalesEscalation).where(SalesEscalation.id == esc.id)
                .values(notify_status="sent" if ok else "failed", notified_at=now if ok else None,
                        notify_error=(error or "")[:1000])
            )
            await db.commit()
        if ok:
            sent.append(str(esc.id))
        else:
            logger.warning("sales_escalation_notify_failed", escalation_id=str(esc.id), error=error)
    return sent
