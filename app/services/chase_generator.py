"""
Voice Agent Platform — Chase Generator (Vasool, phase 5)

The problem: the owner means to ring them, and never does.

A tuition centre is owed ₹4,500 by eleven parents. He knows exactly who they
are. Ringing someone about money is unpleasant, he has a business to run, and
three weeks later he has written it off. This module is what rings instead.

What it does: the moment an invoice is raised, it writes the whole chase —
every step around the due date, each with its own tone and channels — so the
chasing is decided once, when the money becomes owed, rather than depending on
anyone remembering later.

Why there is no second engine
-----------------------------
The build plan's rule is "one engine, two generators": the tick loop, the
escalation ladder, quiet hours, the claim lock and the delivery log are
identical for Nudge and Vasool, and only where the moments come from differs.

That rule is kept here literally. A chase step is an ordinary `occurrence` on
an ordinary `reminder`, pointed at an ordinary `person` — the same three rows
Amma's 9pm tablet uses. So the tick loop already claims them, quiet hours
already apply, the WhatsApp adapter already sends them, the opt-out guard
already stops them, and the delivery log already records them. Phase 5 changed
one line of the engine, and that line is about per-step channels.

The alternative — an `invoice_reminders` table "the same shape as
occurrences" — would have meant a second tick loop, a second claim lock, a
second escalation ladder and a second deliveries table, all of which would
then have to be kept in step with the first set forever.

The one rule that matters more than the rest
--------------------------------------------
Payment cancels everything, immediately. Chasing a man who has already paid is
the fastest way to lose him, and it is the failure that makes a business owner
stop trusting the product. `settle` is called by every route that can change
an invoice's status, rather than being left to a nightly cleanup.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from urllib.parse import quote

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.logger import get_logger
from app.models.chase_policy import (
    DEFAULT_STEPS,
    DEFAULT_STOP_AFTER_DAYS,
    ChasePolicy,
)
from app.models.customer import Customer
from app.models.invoice import Invoice
from app.models.occurrence import TERMINAL_STATUSES, Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.services.timekeeping import combine_local, utcnow

logger = get_logger(__name__)

# What time of day a chase step goes out, in the customer's own timezone.
# Late morning on purpose: a bill arriving at 07:00 reads as nagging, and one
# arriving at 21:00 cannot be acted on until the bank opens anyway.
CHASE_TIME = time(11, 0)


class ChaseError(ValueError):
    """Something about this invoice makes a chase impossible. Shown to the owner."""


# ---------------------------------------------------------------- dates


def billing_date_for(year: int, month: int, day: int) -> date:
    """
    The date a "billed on the Nth" arrangement falls on in a given month.

    The 31st does not exist in February, and a business billing on the 31st
    must not silently skip four months a year — that is a twelfth of its
    revenue never chased. So a day past the end of the month becomes the last
    day of that month, which is what every Indian business means by it anyway.
    """
    if month == 12:
        first_of_next = date(year + 1, 1, 1)
    else:
        first_of_next = date(year, month + 1, 1)
    last_day = (first_of_next - timedelta(days=1)).day
    return date(year, month, min(day, last_day))


# ---------------------------------------------------------------- payment link


def upi_link(*, upi_id: str | None, business: str, amount, note: str) -> str | None:
    """
    A UPI deep link the customer can tap to pay.

    Tapping it opens their UPI app with the business's own ID and the amount
    filled in, and the money moves from their bank straight to the business's
    bank. This platform is never told, which is exactly why the owner's manual
    "mark paid" button has to exist and why phase 6 adds a gateway whose
    webhook can confirm on its own.

    Returns None when the business has not set a UPI ID: a message with a dead
    link in it is worse than one with no link.
    """
    if not upi_id:
        return None
    return (
        "upi://pay"
        f"?pa={quote(upi_id)}"
        f"&pn={quote(business)}"
        f"&am={Decimal(str(amount)):.2f}"
        f"&cu=INR"
        f"&tn={quote(note)[:50]}"
    )


# ---------------------------------------------------------------- raising


@dataclass(frozen=True)
class ChaseStep:
    """One planned contact, before it is a database row."""

    offset_days: int
    tone: str
    channels: list[str]
    due_at: datetime
    local_due_at: datetime


def plan_chase(
    *,
    policy: ChasePolicy | None,
    due_on: date,
    timezone_name: str,
    now: datetime | None = None,
) -> list[ChaseStep]:
    """
    Turn a policy and a due date into the actual moments.

    Steps already in the past are dropped rather than fired immediately. An
    invoice entered late — raised on the 7th for a bill that was due on the
    5th — must not set off the "3 days before" message and the "on the day"
    message the instant it is saved. The customer would get three messages in
    one minute, which reads as a system fault and gets the number reported.
    """
    now = now or utcnow()
    steps = policy.ordered_steps() if policy else list(DEFAULT_STEPS)
    stop_after = policy.stop_after_days if policy else DEFAULT_STOP_AFTER_DAYS

    planned: list[ChaseStep] = []
    for step in steps:
        offset = int(step.get("offset_days", 0))
        if offset > stop_after:
            continue

        day = due_on + timedelta(days=offset)
        due_at, local_due_at = combine_local(day, CHASE_TIME, timezone_name)
        if due_at <= now:
            continue

        channels = [c for c in (step.get("channels") or []) if c]
        if not channels:
            continue

        planned.append(
            ChaseStep(
                offset_days=offset,
                tone=step.get("tone") or "neutral",
                channels=channels,
                due_at=due_at,
                local_due_at=local_due_at,
            )
        )
    return planned


async def default_policy(session: AsyncSession, agent_id) -> ChasePolicy:
    """
    This agent's chase policy, created from the plan's defaults if absent.

    Created on first use rather than when the agent is made, so a business
    that never sends an invoice never gets a row, and one that does gets a
    working ladder without having to configure anything first.
    """
    result = await session.execute(
        select(ChasePolicy)
        .where(ChasePolicy.agent_id == agent_id)
        .order_by(ChasePolicy.is_default.desc(), ChasePolicy.created_at)
    )
    policy = result.scalars().first()
    if policy is not None:
        return policy

    policy = ChasePolicy(
        agent_id=agent_id,
        name="Default",
        steps=list(DEFAULT_STEPS),
        stop_after_days=DEFAULT_STOP_AFTER_DAYS,
        is_default=True,
    )
    session.add(policy)
    await session.flush()
    logger.info("chase_policy_created", agent_id=str(agent_id))
    return policy


async def start_chase(
    session: AsyncSession,
    *,
    invoice: Invoice,
    customer: Customer,
    person: Person,
    policy: ChasePolicy | None,
    business_name: str,
    upi_id: str | None = None,
    now: datetime | None = None,
) -> int:
    """
    Write the chase for one invoice. Returns how many steps were written.

    Three reasons nothing is written, all of them normal:

        the customer opted out   they said STOP; nothing may ever be sent
        the invoice is settled   paid, written off or disputed on arrival
        every step is in the past  entered late — see plan_chase

    The reminder row carries what the engine needs for all the steps. Each
    occurrence carries what differs between them: the tone and the channels.
    """
    now = now or utcnow()

    if person.opted_out_at is not None:
        logger.info("chase_not_started_opted_out", invoice_id=str(invoice.id))
        return 0
    if invoice.is_settled:
        return 0

    steps = plan_chase(
        policy=policy,
        due_on=invoice.due_on,
        timezone_name=person.timezone,
        now=now,
    )
    if not steps:
        logger.info("chase_has_no_future_steps", invoice_id=str(invoice.id))
        return 0

    reminder = Reminder(
        agent_id=invoice.agent_id,
        person_id=person.id,
        title=invoice.description or f"invoice {invoice.number}",
        category="business",
        # Vasool's own intent. Read by the template resolver and the agenda;
        # the wording still comes from the invoice, exactly as before.
        intent="collect",
        schedule_kind="expiry",
        due_date=invoice.due_on,
        # The engine reads this when an occurrence does not override it.
        channel_ladder=steps[0].channels,
        warn_before_days=[-s.offset_days for s in steps],
        time_of_day=CHASE_TIME,
        timezone=person.timezone,
        max_attempts=3,
        # A chase step is worth sending late. Unlike a 21:00 tablet, a bill
        # reminder that goes out at 16:00 instead of 11:00 has lost nothing,
        # so the grace window is a working day rather than two hours.
        grace_minutes=10 * 60,
        notes=f"Chase for invoice {invoice.number}",
    )
    session.add(reminder)
    await session.flush()

    for step in steps:
        session.add(
            Occurrence(
                reminder_id=reminder.id,
                due_at=step.due_at,
                local_due_at=step.local_due_at,
                offset_days=step.offset_days,
                channel_ladder=step.channels,
                tone=step.tone,
                status="scheduled",
            )
        )

    invoice.reminder_id = reminder.id
    invoice.payment_link_url = invoice.payment_link_url or upi_link(
        upi_id=upi_id,
        business=business_name,
        amount=invoice.amount,
        note=invoice.number,
    )
    invoice.updated_at = now

    await session.flush()
    logger.info(
        "chase_started",
        invoice_id=str(invoice.id),
        reminder_id=str(reminder.id),
        steps=len(steps),
    )
    return len(steps)


# ---------------------------------------------------------------- stopping


async def cancel_chase(
    session: AsyncSession, *, invoice: Invoice, reason: str, now: datetime | None = None
) -> int:
    """
    Stop every remaining step for this invoice. Returns how many were stopped.

    Terminal rows are excluded, so a step that already went out stays in the
    history as having gone out. Cancelling it retrospectively would make the
    delivery log disagree with the message sitting in the customer's phone.
    """
    if invoice.reminder_id is None:
        return 0

    now = now or utcnow()
    result = await session.execute(
        update(Occurrence)
        .where(
            Occurrence.reminder_id == invoice.reminder_id,
            Occurrence.status.not_in(TERMINAL_STATUSES),
        )
        .values(
            status="cancelled",
            outcome_reason=reason,
            next_attempt_at=None,
            claimed_at=None,
            updated_at=now,
        )
    )
    stopped = result.rowcount or 0
    if stopped:
        logger.info(
            "chase_cancelled",
            invoice_id=str(invoice.id),
            stopped=stopped,
            reason=reason,
        )
    return stopped


async def settle(
    session: AsyncSession,
    *,
    invoice: Invoice,
    status: str,
    paid_amount=None,
    payment_ref: str | None = None,
    now: datetime | None = None,
) -> int:
    """
    Move an invoice to a settled state and stop chasing it in the same breath.

    Called by every route that can change a status — the owner's "mark paid"
    button, a write-off, a dispute, and in phase 6 the gateway webhook. Doing
    the cancelling here rather than in a nightly job is the difference between
    a customer who has paid getting no further messages and one who gets
    tomorrow morning's.

    Idempotent: settling an already-settled invoice changes nothing and
    reports nothing stopped, because a gateway will deliver its webhook twice.
    """
    now = now or utcnow()

    if invoice.is_settled:
        return 0

    invoice.status = status
    invoice.updated_at = now
    if status == "paid":
        invoice.paid_at = now
        invoice.paid_amount = (
            paid_amount if paid_amount is not None else invoice.amount
        )
        invoice.payment_ref = payment_ref or invoice.payment_ref

    reasons = {
        "paid": "Paid. Nothing further is sent.",
        "written_off": "Written off by the business.",
        "disputed": "Disputed — handed back to the business.",
    }
    return await cancel_chase(
        session,
        invoice=invoice,
        reason=reasons.get(status, "Settled."),
        now=now,
    )


async def record_partial_payment(
    session: AsyncSession,
    *,
    invoice: Invoice,
    amount,
    payment_ref: str | None = None,
    now: datetime | None = None,
) -> str:
    """
    Some of the money arrived. Returns the status the invoice ended on.

    Someone paying ₹2,000 of ₹4,500 must not receive the original message
    again — it asks for the full amount and reads as if the ₹2,000 never
    arrived, which is how a paying customer is insulted into not paying the
    rest. The chase continues, but the composed wording now asks for the
    balance, because message composition reads `paid_amount`.

    A part payment that covers the whole amount settles the invoice, since a
    customer paying in two instalments on the same day is ordinary.
    """
    now = now or utcnow()
    already = Decimal(str(invoice.paid_amount or 0))
    total = already + Decimal(str(amount))
    invoice.paid_amount = total
    invoice.payment_ref = payment_ref or invoice.payment_ref
    invoice.updated_at = now

    if total >= Decimal(str(invoice.amount)):
        await settle(
            session,
            invoice=invoice,
            status="paid",
            paid_amount=total,
            payment_ref=payment_ref,
            now=now,
        )
        return "paid"

    invoice.status = "partly_paid"
    logger.info(
        "invoice_partly_paid",
        invoice_id=str(invoice.id),
        paid=str(total),
        of=str(invoice.amount),
    )
    return "partly_paid"


async def flag_customer_says_paid(
    session: AsyncSession, *, invoice: Invoice, now: datetime | None = None
) -> int:
    """
    The customer tapped "Already paid". Stop chasing while somebody checks.

    This is not payment and must never be recorded as it. But continuing to
    chase a man who has said he paid is the worst outcome available: if he is
    right the business looks incompetent, and if he is wrong the owner finds
    out by looking rather than by the customer being shouted at by a robot.

    So the ladder stops and the invoice stays open, flagged for the owner.
    """
    now = now or utcnow()
    invoice.customer_says_paid_at = now
    invoice.updated_at = now
    return await cancel_chase(
        session,
        invoice=invoice,
        reason="The customer says this is already paid. Waiting for the business to check.",
        now=now,
    )


# ---------------------------------------------------------------- standing billing


async def raise_standing_invoices(
    session: AsyncSession,
    *,
    agent_id,
    business_name: str,
    upi_id: str | None = None,
    today: date | None = None,
    now: datetime | None = None,
) -> list[Invoice]:
    """
    Raise this month's invoices for every customer on a standing arrangement.

    Run nightly. The owner set up "₹4,500 on the 5th" once in January and it
    runs all year; he touches only the exceptions. The alternative is him
    logging in every month to retype the same thirty rows, which he will do
    twice and then stop.

    Safe to run repeatedly on the same day. `last_billed_month` is checked and
    written, so a second run — or a re-run after a crash halfway through —
    bills nobody twice. Billing a customer twice is not a cosmetic bug: it
    produces a real chase for money that is not owed.
    """
    now = now or utcnow()
    today = today or now.date()
    month_key = date(today.year, today.month, 1)

    result = await session.execute(
        select(Customer).where(
            Customer.agent_id == agent_id,
            Customer.archived_at.is_(None),
            Customer.billing_amount.is_not(None),
            Customer.billing_day.is_not(None),
        )
    )
    customers = result.scalars().unique().all()

    raised: list[Invoice] = []
    for customer in customers:
        if customer.last_billed_month == month_key:
            continue
        if billing_date_for(today.year, today.month, customer.billing_day) != today:
            continue

        person = customer.person
        if person is None or person.opted_out_at is not None:
            # Still mark the month, or this runs again every night forever.
            customer.last_billed_month = month_key
            continue

        invoice = Invoice(
            agent_id=agent_id,
            customer_id=customer.id,
            number=await next_invoice_number(session, agent_id=agent_id, on=today),
            description=customer.billing_label or f"{today:%B} bill",
            amount=customer.billing_amount,
            issued_on=today,
            due_on=today,
            status="open",
        )
        session.add(invoice)
        await session.flush()

        policy = await default_policy(session, agent_id)
        await start_chase(
            session,
            invoice=invoice,
            customer=customer,
            person=person,
            policy=policy,
            business_name=business_name,
            upi_id=upi_id,
            now=now,
        )

        customer.last_billed_month = month_key
        customer.updated_at = now
        raised.append(invoice)

    if raised:
        logger.info(
            "standing_invoices_raised", agent_id=str(agent_id), count=len(raised)
        )
    return raised


async def next_invoice_number(session: AsyncSession, *, agent_id, on: date) -> str:
    """
    A readable invoice number: INV-2026-11-0007.

    Readable because it is what both sides quote on the phone, and "the
    seventh one from November" is something a person can hold in their head
    while "a9f3c2e1" is not. Uniqueness is enforced by the database, so a
    collision under load fails the insert rather than producing two invoices
    with one number.
    """
    prefix = f"INV-{on:%Y-%m}-"
    result = await session.execute(
        select(Invoice.number)
        .where(Invoice.agent_id == agent_id, Invoice.number.like(f"{prefix}%"))
        .order_by(Invoice.number.desc())
        .limit(1)
    )
    last = result.scalars().first()
    counter = 1
    if last:
        try:
            counter = int(last.rsplit("-", 1)[1]) + 1
        except (IndexError, ValueError):
            counter = 1
    return f"{prefix}{counter:04d}"


# ---------------------------------------------------------------- ageing


# The buckets on the owner's screen. This is the product: the pile of money he
# had written off, with a number next to it.
AGEING_BUCKETS = (
    ("not_yet_due", None, -1),
    ("overdue_1_7", 1, 7),
    ("overdue_8_30", 8, 30),
    ("overdue_over_30", 31, None),
)


def ageing_bucket(days_overdue: int) -> str:
    """Which bucket an invoice falls in, given how late it is."""
    if days_overdue <= 0:
        return "not_yet_due"
    if days_overdue <= 7:
        return "overdue_1_7"
    if days_overdue <= 30:
        return "overdue_8_30"
    return "overdue_over_30"
