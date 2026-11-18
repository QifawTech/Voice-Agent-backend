"""
Voice Agent Platform — Chase Policy (Vasool, phase 5)

The problem: one reminder does not collect money, and ten lose the customer.

Send a single polite WhatsApp on the due date and a busy man forgets it in an
hour. Ring him every day for a fortnight and he pays, once, and never works
with that business again. What collects money is a small number of contacts
that change temperature as the date slips:

    3 days before due    friendly   WhatsApp
    on the due date      friendly   WhatsApp, then call
    3 days after         neutral    call
    7 days after         firm       call, then WhatsApp
   14 days after         stop, and hand it back to the owner

Same facts at every step. Different temperature. A firm message from a
stranger gets reported to WhatsApp; a polite one gets paid.

This row is that ladder, stored once per business rather than retyped per
invoice. Raising an invoice reads it and writes the steps immediately.

The hard stop is not optional
-----------------------------
`stop_after_days` is why this never becomes harassment. After the last step
the system stops and tells the owner, who can then decide to ring himself, to
write it off, or to let it go. A chase that runs forever is a sender that gets
reported, and on a shared WhatsApp number one reported sender takes down every
other business on the platform.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

# How a message is worded at a given step. Not a style setting — it is the
# difference between being paid and being blocked.
TONES = ("friendly", "neutral", "firm")

# What a business gets before it has configured anything. Taken from the build
# plan, and deliberately front-loaded with WhatsApp: it is the cheapest rung
# and the one that leaves the payment link sitting in the customer's chat.
DEFAULT_STEPS = [
    {"offset_days": -3, "tone": "friendly", "channels": ["whatsapp", "email"]},
    {"offset_days": 0, "tone": "friendly", "channels": ["whatsapp", "call", "email"]},
    {"offset_days": 3, "tone": "neutral", "channels": ["call", "whatsapp", "email"]},
    {"offset_days": 7, "tone": "firm", "channels": ["call", "whatsapp", "email"]},
]

DEFAULT_STOP_AFTER_DAYS = 14


class ChasePolicy(Base):
    """The ladder of steps a business chases an unpaid invoice with."""

    __tablename__ = "chase_policies"
    __table_args__ = (
        Index("ix_chase_policies_agent_id", "agent_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )

    name: Mapped[str] = mapped_column(
        String(100), nullable=False, default="Default"
    )

    # [{offset_days, tone, channels}, ...] — negative is before the due date.
    # JSON rather than a table of its own: these are read all at once, written
    # all at once, and never queried across businesses.
    steps: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # Days after the due date at which chasing stops for good.
    stop_after_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=DEFAULT_STOP_AFTER_DAYS
    )

    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def ordered_steps(self) -> list[dict]:
        """
        The steps in the order they happen, with anything past the hard stop
        dropped.

        Sorting here rather than trusting the stored order means a policy
        edited in the dashboard cannot produce a chase that goes firm before
        it has been friendly.
        """
        steps = [s for s in (self.steps or []) if isinstance(s, dict)]
        steps = [
            s
            for s in steps
            if int(s.get("offset_days", 0)) <= self.stop_after_days
        ]
        return sorted(steps, key=lambda s: int(s.get("offset_days", 0)))

    def __repr__(self) -> str:
        return (
            f"<ChasePolicy(agent_id={self.agent_id}, "
            f"steps={len(self.steps or [])}, stop_after={self.stop_after_days})>"
        )
