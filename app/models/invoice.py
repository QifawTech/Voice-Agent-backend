"""
Voice Agent Platform — Invoice (Vasool, phase 5)

The problem: the owner has written this money off, and nobody is chasing it.

A tuition centre is owed ₹4,500 by eleven parents. The owner knows. He has
meant to ring them for three weeks. He will not, because ringing someone about
money is unpleasant and he has a business to run. This row is the thing that
rings instead.

What an invoice is here
-----------------------
One amount, owed by one customer, due on one date. Raising it immediately
writes the whole chase — four reminder moments around that date — so the
chasing is decided once, at the moment the money becomes owed, rather than
depending on anyone remembering later.

The one rule that matters more than the rest
--------------------------------------------
The moment this turns paid, every remaining chase step is cancelled. Chasing
someone who has already paid is the fastest way to lose a customer, and it is
the failure that makes a business owner stop trusting the product entirely.
That is why `mark_paid` also cancels, rather than leaving it to a later job.

Why `customer_says_paid_at` exists separately from `paid_at`
------------------------------------------------------------
They are different claims and must never be confused. `customer_says_paid_at`
is Kumar tapping "Already paid" on WhatsApp — useful, and it stops the chasing
at once, but it is not money in the bank. `paid_at` is the owner confirming it,
or a payment gateway webhook saying so. The first silences the ladder while
somebody checks; the second closes the invoice.

Without that split the owner has two bad options: keep chasing a man who says
he has paid, or mark it paid on his word. This is the third.
"""

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# open         raised, not yet settled
# partly_paid  some money arrived. Someone paying ₹2,000 of ₹4,500 must get a
#              different message, not the original one again.
# paid         settled, by any route
# written_off  the owner gave up on it. Stops chasing, keeps the history.
# disputed     the customer says it is wrong. Stops chasing; needs a human.
INVOICE_STATUSES = ("open", "partly_paid", "paid", "written_off", "disputed")

# Statuses where the chase must not continue. Three of them are not "paid",
# and that is the point: a disputed invoice that keeps ringing is how a
# disagreement becomes a lost customer.
SETTLED_STATUSES = ("paid", "written_off", "disputed")


class Invoice(Base):
    """One amount owed, and everything known about getting it paid."""

    __tablename__ = "invoices"
    __table_args__ = (
        # An invoice number is the thing both sides quote on the phone, so two
        # invoices with the same number inside one business is a conversation
        # nobody can finish.
        UniqueConstraint("agent_id", "number", name="uq_invoices_agent_number"),
        Index("ix_invoices_customer_id", "customer_id"),
        Index("ix_invoices_agent_status", "agent_id", "status"),
        Index("ix_invoices_due_on", "due_on"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("customers.id", ondelete="CASCADE"),
        nullable=False,
    )

    # What both sides call it. Generated if the owner does not type one.
    number: Mapped[str] = mapped_column(String(64), nullable=False)
    # What it is for, in the words the customer will hear: "October fees".
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)

    amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    issued_on: Mapped[date] = mapped_column(Date, nullable=False)
    due_on: Mapped[date] = mapped_column(Date, nullable=False)

    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="open"
    )

    # ---- Settlement ----
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    paid_amount: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    # A UTR, a cheque number, "cash", or a gateway's reference.
    payment_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # The customer's own claim, which is not the same as being paid. See the
    # module docstring.
    customer_says_paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # ---- The link in every message ----
    #
    # Phase 5 fills this with a UPI deep link built from the business's own
    # upi_id. That moves money straight from the customer's bank to the
    # business's bank and tells this platform nothing, which is exactly why
    # the manual tick above has to exist. Phase 6 replaces it with a gateway
    # link whose webhook can confirm payment on its own.
    payment_link_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    payment_order_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # The chase. One reminder row per invoice, whose occurrences are the steps.
    # Null means this invoice is not being chased — raised already settled, or
    # raised for a customer who has opted out.
    reminder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("reminders.id", ondelete="SET NULL"),
        nullable=True,
    )

    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    customer = relationship("Customer", back_populates="invoices")

    @property
    def is_settled(self) -> bool:
        """Whether the chase must stop, for any reason."""
        return self.status in SETTLED_STATUSES

    @property
    def outstanding(self) -> float:
        """How much is still owed. Never negative."""
        paid = float(self.paid_amount or 0)
        return max(float(self.amount) - paid, 0.0)

    def days_overdue(self, today: date) -> int:
        """Days past the due date. Negative means not due yet."""
        return (today - self.due_on).days

    def __repr__(self) -> str:
        return (
            f"<Invoice(number='{self.number}', amount={self.amount}, "
            f"due={self.due_on}, status='{self.status}')>"
        )
