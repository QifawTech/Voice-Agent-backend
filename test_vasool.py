"""
Tests for Vasool — phase 5.

The pure logic needs no database: billing dates, UPI links, rupee formatting,
the tone ladder, chase planning and the ageing buckets. The chase itself needs
Postgres, because the whole claim of this phase is that a chase step is an
ordinary occurrence the existing engine drives — and that is only worth
anything if it is proved against the real engine and the real tables.

What they cannot prove: that a customer pays.

Run:

    python test_vasool.py

Needs Postgres up (docker compose up -d postgres) and the migrations applied.
Exits non-zero if any check fails.
"""

import asyncio
import os
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
os.environ.setdefault("SECRET_KEY", "test-secret-not-used")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key-not-used")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import select  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.chase_policy import DEFAULT_STEPS, ChasePolicy  # noqa: E402
from app.models.customer import Customer  # noqa: E402
from app.models.invoice import Invoice  # noqa: E402
from app.models.occurrence import Occurrence  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.reminder import Reminder  # noqa: E402
from app.services import chase_generator, message_builder  # noqa: E402
from app.services.chase_generator import (  # noqa: E402
    ageing_bucket,
    billing_date_for,
    plan_chase,
    upi_link,
)

RESULTS = []

# Accounts this run created, deleted at the end.
#
# Without this the suite leaves a business, two customers and a pile of
# invoices behind on every run, and a developer's database fills with
# "Spice Garden" rows that look real on the dashboard. Deleting the account
# is enough: agents, people, customers, invoices, reminders and occurrences
# all cascade from it.
CREATED_ACCOUNTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


async def cleanup():
    """Remove everything this run created."""
    if not CREATED_ACCOUNTS:
        return
    async with async_session_factory() as session:
        for account_id in CREATED_ACCOUNTS:
            account = (
                await session.execute(
                    select(Account).where(Account.id == account_id)
                )
            ).scalar_one_or_none()
            if account is not None:
                await session.delete(account)
        await session.commit()
    print(f"\nCleaned up {len(CREATED_ACCOUNTS)} test accounts.")


# ---------------------------------------------------------------- 1. dates


def test_billing_dates():
    print("\n1. 'The 5th of every month' survives February")
    check("a normal month", billing_date_for(2026, 11, 5) == date(2026, 11, 5))
    # A business billing on the 31st must not silently skip four months a
    # year. That is a twelfth of its revenue never chased.
    check("the 31st in February", billing_date_for(2026, 2, 31) == date(2026, 2, 28))
    check("the 31st in April", billing_date_for(2026, 4, 31) == date(2026, 4, 30))
    check("the 30th in February", billing_date_for(2026, 2, 30) == date(2026, 2, 28))
    check("a leap February", billing_date_for(2024, 2, 31) == date(2024, 2, 29))
    check("December rolls the year", billing_date_for(2026, 12, 31) == date(2026, 12, 31))
    check("the 1st", billing_date_for(2026, 6, 1) == date(2026, 6, 1))


# ---------------------------------------------------------------- 2. money


def test_rupee_formatting():
    print("\n2. Amounts read the way an Indian reader expects")
    f = message_builder.format_rupees
    check("hundreds", f(500) == "₹500", f(500))
    check("thousands", f(4500) == "₹4,500", f(4500))
    # Lakhs group in twos. ₹124,500 is the giveaway that a message was written
    # by someone who does not live here, and a message that looks foreign
    # looks like a scam.
    check("a lakh groups in twos", f(124500) == "₹1,24,500", f(124500))
    check("a crore", f(10000000) == "₹1,00,00,000", f(10000000))
    check("rounds to whole rupees", f(Decimal("4500.49")) == "₹4,500", f(Decimal("4500.49")))


def test_upi_link():
    print("\n3. The payment link, or honestly nothing")
    link = upi_link(
        upi_id="spicegarden@okhdfc",
        business="Spice Garden",
        amount=Decimal("4500"),
        note="INV-2026-11-0001",
    )
    check("it is a upi link", link.startswith("upi://pay?"), link)
    check("it carries the business's own id", "pa=spicegarden%40okhdfc" in link, link)
    check("it carries the amount", "am=4500.00" in link, link)
    check("it is in rupees", "cu=INR" in link)
    check("it names the invoice", "INV-2026-11-0001" in link)
    check("the business name is escaped", "pn=Spice%20Garden" in link, link)
    # A message with a dead link in it is worse than one with no link.
    check(
        "no UPI id means no link at all",
        upi_link(upi_id=None, business="X", amount=1, note="n") is None,
    )
    check(
        "an empty UPI id means no link",
        upi_link(upi_id="", business="X", amount=1, note="n") is None,
    )


# ---------------------------------------------------------------- 4. ageing


def test_ageing_buckets():
    print("\n4. How late the money is")
    check("not due yet", ageing_bucket(-5) == "not_yet_due")
    check("due today is not overdue", ageing_bucket(0) == "not_yet_due")
    check("one day late", ageing_bucket(1) == "overdue_1_7")
    check("seven days late", ageing_bucket(7) == "overdue_1_7")
    check("eight days late", ageing_bucket(8) == "overdue_8_30")
    check("thirty days late", ageing_bucket(30) == "overdue_8_30")
    check("thirty-one days late", ageing_bucket(31) == "overdue_over_30")
    check("a year late", ageing_bucket(400) == "overdue_over_30")


# ---------------------------------------------------------------- 5. planning


def test_chase_planning():
    print("\n5. The ladder of steps around a due date")
    policy = ChasePolicy(
        agent_id=uuid.uuid4(),
        steps=list(DEFAULT_STEPS),
        stop_after_days=14,
    )
    now = datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc)
    steps = plan_chase(
        policy=policy, due_on=date(2026, 11, 20), timezone_name="Asia/Kolkata", now=now
    )
    check("four steps from the default policy", len(steps) == 4, str(len(steps)))
    check(
        "they are in date order",
        [s.offset_days for s in steps] == [-3, 0, 3, 7],
        str([s.offset_days for s in steps]),
    )
    check(
        "the temperature only rises",
        [s.tone for s in steps] == ["friendly", "friendly", "neutral", "firm"],
        str([s.tone for s in steps]),
    )
    check(
        "the first step is three days before the due date",
        steps[0].local_due_at.date() == date(2026, 11, 17),
        str(steps[0].local_due_at),
    )
    check("they go out at 11:00 local", steps[0].local_due_at.hour == 11)
    # 11:00 IST is 05:30 UTC. Storing the wall clock without converting is the
    # bug that fires a chase at 16:30 in the customer's afternoon.
    check(
        "stored as the right UTC instant",
        steps[0].due_at == datetime(2026, 11, 17, 5, 30, tzinfo=timezone.utc),
        str(steps[0].due_at),
    )

    # An invoice entered late must not fire its past steps immediately. Three
    # messages in one minute reads as a fault and gets the number reported.
    # Due 20 Nov, entered on the 21st: the -3 and 0 steps are gone, and the
    # +3 and +7 steps are still ahead.
    late = plan_chase(
        policy=policy,
        due_on=date(2026, 11, 20),
        timezone_name="Asia/Kolkata",
        now=datetime(2026, 11, 21, 6, 0, tzinfo=timezone.utc),
    )
    check("past steps are dropped, not fired", len(late) == 2, str(len(late)))
    check(
        "only the future steps are left",
        [s.offset_days for s in late] == [3, 7],
        str([s.offset_days for s in late]),
    )
    check("and it opens at the tone it had reached", late[0].tone == "neutral")

    # Entered after every step has passed: nothing at all, rather than a
    # burst of four messages about a bill from last month.
    far_too_late = plan_chase(
        policy=policy,
        due_on=date(2026, 11, 20),
        timezone_name="Asia/Kolkata",
        now=datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc),
    )
    check("an old invoice is never chased at all", len(far_too_late) == 0)

    # The hard stop. "It never chases forever."
    long_policy = ChasePolicy(
        agent_id=uuid.uuid4(),
        steps=[
            {"offset_days": 0, "tone": "friendly", "channels": ["email"]},
            {"offset_days": 30, "tone": "firm", "channels": ["email"]},
        ],
        stop_after_days=14,
    )
    capped = plan_chase(
        policy=long_policy,
        due_on=date(2026, 11, 20),
        timezone_name="Asia/Kolkata",
        now=now,
    )
    check("a step past the hard stop is dropped", len(capped) == 1, str(len(capped)))

    check(
        "no policy falls back to the plan's default ladder",
        len(plan_chase(policy=None, due_on=date(2026, 11, 20), timezone_name="Asia/Kolkata", now=now)) == 4,
    )


def test_tone_selection():
    print("\n6. Tone comes from the step, and never defaults to firm")
    occurrence = Occurrence()
    occurrence.tone = "friendly"
    occurrence.offset_days = 7
    check("the step's own tone wins", message_builder.chase_tone(occurrence) == "friendly")

    # An occurrence written before tones existed must not start shouting.
    occurrence.tone = None
    occurrence.offset_days = -3
    check("before due falls back to friendly", message_builder.chase_tone(occurrence) == "friendly")
    occurrence.offset_days = 0
    check("on the day is friendly", message_builder.chase_tone(occurrence) == "friendly")
    occurrence.offset_days = 3
    check("three days late is neutral", message_builder.chase_tone(occurrence) == "neutral")
    occurrence.offset_days = 7
    check("a week late is firm", message_builder.chase_tone(occurrence) == "firm")
    occurrence.offset_days = None
    check("no offset at all is friendly", message_builder.chase_tone(occurrence) == "friendly")


# ---------------------------------------------------------------- database


async def _fixture(session, *, upi="spicegarden@okhdfc"):
    """One business, one customer, ready to be invoiced."""
    account = Account(
        name="Spice Garden",
        slug=f"sg-{uuid.uuid4().hex[:8]}",
        upi_id=upi,
    )
    session.add(account)
    await session.flush()
    CREATED_ACCOUNTS.append(account.id)

    agent = Agent(
        account_id=account.id,
        type="vasool",
        name="Payment reminders",
        slug=f"pay-{uuid.uuid4().hex[:8]}",
    )
    session.add(agent)
    await session.flush()

    person = Person(
        agent_id=agent.id,
        name="Kumar",
        phone="+919841000000",
        email="kumar@example.com",
        language="tamil",
        timezone="Asia/Kolkata",
        consent_confirmed_at=datetime.now(timezone.utc),
    )
    session.add(person)
    await session.flush()

    customer = Customer(
        agent_id=agent.id,
        person_id=person.id,
        billing_amount=Decimal("4500"),
        billing_day=5,
        billing_label="Monthly retainer",
    )
    session.add(customer)
    await session.flush()
    customer.person = person
    return account, agent, person, customer


async def _invoice(session, agent, customer, *, due_on, amount="4500"):
    invoice = Invoice(
        agent_id=agent.id,
        customer_id=customer.id,
        number=await chase_generator.next_invoice_number(
            session, agent_id=agent.id, on=date.today()
        ),
        description="October bill",
        amount=Decimal(amount),
        issued_on=date.today(),
        due_on=due_on,
        status="open",
    )
    session.add(invoice)
    await session.flush()
    return invoice


async def test_chase_is_ordinary_occurrences():
    print("\n7. A chase step is an ordinary occurrence the existing engine drives")
    async with async_session_factory() as session:
        _account, agent, person, customer = await _fixture(session)
        due = date.today() + timedelta(days=20)
        invoice = await _invoice(session, agent, customer, due_on=due)

        policy = await chase_generator.default_policy(session, agent.id)
        written = await chase_generator.start_chase(
            session,
            invoice=invoice,
            customer=customer,
            person=person,
            policy=policy,
            business_name="Spice Garden",
            upi_id="spicegarden@okhdfc",
        )
        await session.commit()

        check("four steps written", written == 4, str(written))
        check("the invoice points at its chase", invoice.reminder_id is not None)

        rows = (
            (
                await session.execute(
                    select(Occurrence)
                    .where(Occurrence.reminder_id == invoice.reminder_id)
                    .order_by(Occurrence.due_at)
                )
            )
            .scalars()
            .all()
        )
        check("they are rows in `occurrences`", len(rows) == 4, str(len(rows)))
        check("all scheduled", all(r.status == "scheduled" for r in rows))
        # The per-step override is the one engine change phase 5 needed.
        check(
            "each step carries its own channels",
            [r.channel_ladder for r in rows]
            == [s["channels"] for s in DEFAULT_STEPS],
        )
        check(
            "each step carries its own tone",
            [r.tone for r in rows] == ["friendly", "friendly", "neutral", "firm"],
        )

        reminder = (
            await session.execute(
                select(Reminder).where(Reminder.id == invoice.reminder_id)
            )
        ).scalar_one()
        check("the chase is a real reminder row", reminder is not None)
        check("owned by the customer's person", reminder.person_id == person.id)
        # A bill reminder sent at 16:00 instead of 11:00 has lost nothing,
        # unlike a 21:00 tablet.
        check("its grace window is a working day", reminder.grace_minutes == 600)

        check(
            "the payment link was built from the business's own UPI id",
            "spicegarden%40okhdfc" in (invoice.payment_link_url or ""),
            invoice.payment_link_url,
        )


async def test_payment_cancels_everything():
    print("\n8. Payment stops the chase in the same breath")
    async with async_session_factory() as session:
        _account, agent, person, customer = await _fixture(session)
        invoice = await _invoice(
            session, agent, customer, due_on=date.today() + timedelta(days=20)
        )
        policy = await chase_generator.default_policy(session, agent.id)
        await chase_generator.start_chase(
            session,
            invoice=invoice,
            customer=customer,
            person=person,
            policy=policy,
            business_name="Spice Garden",
            upi_id="x@y",
        )
        await session.commit()

        stopped = await chase_generator.settle(
            session, invoice=invoice, status="paid"
        )
        await session.commit()

        check("every remaining step stopped", stopped == 4, str(stopped))
        check("the invoice is paid", invoice.status == "paid")
        check("with a timestamp", invoice.paid_at is not None)
        check("and the full amount recorded", Decimal(str(invoice.paid_amount)) == Decimal("4500"))

        left = (
            await session.execute(
                select(Occurrence).where(
                    Occurrence.reminder_id == invoice.reminder_id,
                    Occurrence.status == "scheduled",
                )
            )
        ).scalars().all()
        check("nothing is still waiting to be sent", len(left) == 0, str(len(left)))

        # A gateway will deliver its webhook twice. Settling twice must be a
        # no-op rather than a second cancellation or a second payment.
        again = await chase_generator.settle(session, invoice=invoice, status="paid")
        check("settling twice changes nothing", again == 0, str(again))


async def test_partial_payment():
    print("\n9. Part payment asks for the balance, not the original figure")
    async with async_session_factory() as session:
        _account, agent, person, customer = await _fixture(session)
        invoice = await _invoice(
            session, agent, customer, due_on=date.today() + timedelta(days=20)
        )
        policy = await chase_generator.default_policy(session, agent.id)
        await chase_generator.start_chase(
            session,
            invoice=invoice,
            customer=customer,
            person=person,
            policy=policy,
            business_name="Spice Garden",
            upi_id="x@y",
        )
        await session.commit()

        status = await chase_generator.record_partial_payment(
            session, invoice=invoice, amount=Decimal("2000")
        )
        await session.commit()

        check("the invoice is partly paid", status == "partly_paid", status)
        check("the balance is right", Decimal(str(invoice.outstanding)) == Decimal("2500"))

        still = (
            await session.execute(
                select(Occurrence).where(
                    Occurrence.reminder_id == invoice.reminder_id,
                    Occurrence.status == "scheduled",
                )
            )
        ).scalars().all()
        check("the chase continues", len(still) == 4, str(len(still)))

        # Someone who paid ₹2,000 and is asked for ₹4,500 again concludes the
        # business has lost his money.
        reminder = (
            await session.execute(
                select(Reminder).where(Reminder.id == invoice.reminder_id)
            )
        ).scalar_one()
        reminder.invoice = invoice
        reminder.agent = agent
        agent.account = _account
        message = message_builder.build_chase(
            reminder=reminder, person=person, occurrence=still[0], channel="email"
        )
        check(
            "the message asks for the balance",
            "₹2,500" in message.body,
            message.body.split("\n")[2],
        )
        check(
            "and says what was already received",
            "₹2,000" in message.body and "₹4,500" in message.body,
        )

        # Paying the rest settles it.
        final = await chase_generator.record_partial_payment(
            session, invoice=invoice, amount=Decimal("2500")
        )
        await session.commit()
        check("paying the rest settles it", final == "paid", final)
        check("the chase is over", invoice.status == "paid")


async def test_opted_out_is_never_chased():
    print("\n10. Someone who said STOP is never chased")
    async with async_session_factory() as session:
        _account, agent, person, customer = await _fixture(session)
        person.opted_out_at = datetime.now(timezone.utc)
        person.opt_out_reason = "Said STOP on WhatsApp"
        await session.flush()

        invoice = await _invoice(
            session, agent, customer, due_on=date.today() + timedelta(days=20)
        )
        policy = await chase_generator.default_policy(session, agent.id)
        written = await chase_generator.start_chase(
            session,
            invoice=invoice,
            customer=customer,
            person=person,
            policy=policy,
            business_name="Spice Garden",
            upi_id="x@y",
        )
        await session.commit()

        check("no chase is written at all", written == 0, str(written))
        check("and no reminder row either", invoice.reminder_id is None)
        # The invoice still exists. The money is still owed — it just cannot
        # be chased by this platform.
        check("the invoice still stands", invoice.status == "open")


async def test_customer_says_paid():
    print("\n11. 'Already paid' stops the chasing without recording payment")
    async with async_session_factory() as session:
        _account, agent, person, customer = await _fixture(session)
        invoice = await _invoice(
            session, agent, customer, due_on=date.today() + timedelta(days=20)
        )
        policy = await chase_generator.default_policy(session, agent.id)
        await chase_generator.start_chase(
            session,
            invoice=invoice,
            customer=customer,
            person=person,
            policy=policy,
            business_name="Spice Garden",
            upi_id="x@y",
        )
        await session.commit()

        stopped = await chase_generator.flag_customer_says_paid(
            session, invoice=invoice
        )
        await session.commit()

        check("the chase stops", stopped == 4, str(stopped))
        check("the claim is recorded", invoice.customer_says_paid_at is not None)
        # The distinction that matters: a claim is not money.
        check("but the invoice is NOT paid", invoice.status == "open", invoice.status)
        check("and no amount was recorded", invoice.paid_amount is None)


async def test_standing_billing():
    print("\n12. Standing billing raises the month's invoices, once")
    async with async_session_factory() as session:
        _account, agent, person, customer = await _fixture(session)
        await session.commit()

        today = date.today().replace(day=1) + timedelta(days=4)  # the 5th
        raised = await chase_generator.raise_standing_invoices(
            session,
            agent_id=agent.id,
            business_name="Spice Garden",
            upi_id="x@y",
            today=today,
        )
        await session.commit()

        check("one invoice raised", len(raised) == 1, str(len(raised)))
        check("for the standing amount", Decimal(str(raised[0].amount)) == Decimal("4500"))
        check("with the arrangement's label", raised[0].description == "Monthly retainer")
        check("and a readable number", raised[0].number.startswith("INV-"), raised[0].number)

        # Billing a customer twice produces a real chase for money that is not
        # owed, which is not a cosmetic bug.
        again = await chase_generator.raise_standing_invoices(
            session,
            agent_id=agent.id,
            business_name="Spice Garden",
            upi_id="x@y",
            today=today,
        )
        await session.commit()
        check("running it again bills nobody twice", len(again) == 0, str(len(again)))

        # The wrong day of the month raises nothing.
        other_day = today + timedelta(days=1)
        none_today = await chase_generator.raise_standing_invoices(
            session,
            agent_id=agent.id,
            business_name="Spice Garden",
            upi_id="x@y",
            today=other_day,
        )
        check("and nothing on the wrong day", len(none_today) == 0)


async def test_engine_drives_a_chase():
    print("\n13. The existing engine sends a chase with no changes to it")
    from app.services.channels.base import SendResult
    from app.services.reminder_engine import ReminderEngine

    sent = []

    class RecordingChannel:
        name = "email"
        provider = "test"

        def is_configured(self):
            return True

        async def send(self, *, person=None, reminder=None, occurrence=None, message=None, **_):
            sent.append((person.name, message.subject, message.body))
            return SendResult(
                status="sent", provider="test", recipient=person.email,
                provider_message_id="test-1",
            )

    async with async_session_factory() as session:
        _account, agent, person, customer = await _fixture(session)
        invoice = await _invoice(
            session, agent, customer, due_on=date.today() + timedelta(days=20)
        )
        policy = ChasePolicy(
            agent_id=agent.id,
            steps=[{"offset_days": 0, "tone": "neutral", "channels": ["email"]}],
            stop_after_days=14,
        )
        session.add(policy)
        await session.flush()
        await chase_generator.start_chase(
            session,
            invoice=invoice,
            customer=customer,
            person=person,
            policy=policy,
            business_name="Spice Garden",
            upi_id="spicegarden@okhdfc",
        )
        await session.commit()

        # Pull the step into the past so the tick claims it now.
        occurrence = (
            await session.execute(
                select(Occurrence).where(Occurrence.reminder_id == invoice.reminder_id)
            )
        ).scalars().first()
        occurrence.due_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        await session.commit()
        occurrence_id = occurrence.id

    engine = ReminderEngine(channels={"email": RecordingChannel()})
    stats = await engine.tick(limit=10)
    check("the ordinary tick claimed it", stats.claimed >= 1, str(stats))
    check("and sent it", len(sent) >= 1, f"{len(sent)} sent")

    if sent:
        _name, subject, body = sent[-1]
        check("the wording is a chase, not a reminder", "overdue" in subject.lower() or "due" in subject.lower(), subject)
        check("it names the business", "Spice Garden" in body, subject)
        check("it states the amount", "₹4,500" in body)
        check("it carries the payment link", "upi://pay" in body)
        # Required on every message a business sends to a third party.
        check("it offers a way out", "STOP" in body)

    async with async_session_factory() as session:
        after = (
            await session.execute(
                select(Occurrence).where(Occurrence.id == occurrence_id)
            )
        ).scalar_one()
        check("the occurrence is marked sent", after.status == "sent", after.status)


# ---------------------------------------------------------------- runner


async def main():
    print("=" * 70)
    print("Vasool — phase 5")
    print("=" * 70)

    test_billing_dates()
    test_rupee_formatting()
    test_upi_link()
    test_ageing_buckets()
    test_chase_planning()
    test_tone_selection()

    for test in (
        test_chase_is_ordinary_occurrences,
        test_payment_cancels_everything,
        test_partial_payment,
        test_opted_out_is_never_chased,
        test_customer_says_paid,
        test_standing_billing,
        test_engine_drives_a_chase,
    ):
        try:
            await test()
        except Exception as exc:  # noqa: BLE001
            import traceback

            RESULTS.append((test.__name__, False, f"{type(exc).__name__}: {exc}"))
            print(f"  ERROR  {test.__name__}")
            traceback.print_exc()

    try:
        await cleanup()
    except Exception as exc:  # noqa: BLE001
        # Never fail the run over cleanup. A leftover test account is untidy;
        # a suite that reports failure because of its own housekeeping is
        # worse, because it trains people to ignore a red result.
        print(f"\nCleanup did not finish: {exc}")

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 70)
    print(f"{passed}/{total} checks passed")
    print("=" * 70)
    if passed != total:
        print("\nFailures:")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  - {name}: {detail}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
