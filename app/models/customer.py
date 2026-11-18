"""
Voice Agent Platform — Customer (Vasool, phase 5)

The problem: a customer is two different things at once, and only one of them
is new.

Kumar owes Spice Garden ₹4,500 every month. That arrangement is new — nothing
in this platform knew about money owed before phase 5. But *reaching* Kumar is
not new at all. He has a phone, a WhatsApp number, a language he actually
speaks, hours he must not be disturbed in, and the right to say STOP and never
hear from us again. Every one of those already exists on `people`, and every
channel adapter, the quiet-hours check, the opt-out guard and the whole
escalation ladder already read them.

So a customer is a `person` row plus this one. The person is who we can reach;
this row is what they owe and when. Duplicating name, phone, language and
opted_out_at into a second table would have meant a second code path in the
voice adapter, a second one in WhatsApp, a second opt-out check, and a second
place for someone who said STOP to be forgotten about. The build plan's own
rule for the engine — one engine, two generators — only holds if the thing
being reminded is the same shape on both sides.

What is deliberately NOT here
-----------------------------
`opted_out_at` lives on the person, never on the customer, and the owner can
never edit it. If a business owner can re-enable someone who said STOP, the
platform's WhatsApp number gets reported and every other account sending
through it goes dark — not just his.
"""

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Customer(Base):
    """Someone who owes a business money, and the standing arrangement."""

    __tablename__ = "customers"
    __table_args__ = (
        # One customer row per person. The person is the identity; this is the
        # money attached to it.
        UniqueConstraint("person_id", name="uq_customers_person"),
        Index("ix_customers_agent_id", "agent_id"),
        Index("ix_customers_billing_day", "billing_day"),
        Index("ix_customers_archived_at", "archived_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )
    person_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("people.id", ondelete="CASCADE"),
        nullable=False,
    )

    # ---- The standing arrangement ----
    #
    # "₹4,500 on the 5th of every month." Set up once in January and it runs
    # all year. The alternative is the owner logging in every month to retype
    # the same thirty rows, which he will do twice and then stop — and a
    # product he stops using is a product he cancels.
    #
    # Both null means no standing arrangement: this customer is billed only by
    # one-off invoices, which is normal for irregular work.
    billing_amount: Mapped[float | None] = mapped_column(
        Numeric(12, 2), nullable=True
    )

    # 1 to 31. A customer billed on the 31st in February is billed on the last
    # day of February instead — see `billing_date_for` below. Silently skipping
    # those months would lose a twelfth of a business's revenue a year.
    billing_day: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # What the invoice is for, when one is raised automatically.
    # "October retainer", "Monthly maintenance".
    billing_label: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # The last month a standing invoice was raised, as the first of that month.
    # Checked before raising another, so the nightly job can run twice in one
    # day — or be re-run after a failure — without billing anybody twice.
    last_billed_month: Mapped[date | None] = mapped_column(Date, nullable=True)

    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Never hard-deleted. The invoice history has to survive a customer
    # leaving, because last year's ₹54,000 is still part of this business's
    # books.
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    person = relationship("Person", lazy="joined")
    invoices = relationship(
        "Invoice", back_populates="customer", cascade="all, delete-orphan"
    )

    @property
    def is_active(self) -> bool:
        """Archived customers are not billed and not chased."""
        return self.archived_at is None

    @property
    def has_standing_billing(self) -> bool:
        return self.billing_amount is not None and self.billing_day is not None

    def __repr__(self) -> str:
        return (
            f"<Customer(id={self.id}, person_id={self.person_id}, "
            f"billing={self.billing_amount}/{self.billing_day})>"
        )
