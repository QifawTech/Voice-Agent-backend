"""
Tests for universal reminders: intents, stages, one-time schedules, advance
warnings, bounded follow-ups, and the preset catalogue.

The problems these guard against, each one a real way this goes wrong:

  - A passport, a flight and a birthday all said "due on DATE".
  - A gas bill warned two days early said "expires in 2 days".
  - Paying December's bill either closed nothing or closed every month.
  - A follow-up claimed "you have not paid" when nobody had replied.
  - A cancellation reminder promised "free" cancellation we know nothing about.
  - A birthday or an auto-debit notice rang someone because they did not reply.
  - A preset in the catalogue that cannot actually generate a reminder.

Part 1 needs no database. Part 2 runs against the isolated test database.

    docker compose -f docker-compose.test.yml up -d
    python test_reminder_intents.py
"""

import asyncio
import os
import sys
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import delete, select  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.occurrence import Occurrence  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.reminder import Reminder  # noqa: E402
from app.schemas.reminder import ReminderCreate, check_schedule  # noqa: E402
from app.services import intent_wording, message_builder  # noqa: E402
from app.services.channels.base import SendResult, UnconfiguredChannel  # noqa: E402
from app.services.occurrence_generator import generate  # noqa: E402
from app.services.reminder_engine import ReminderEngine  # noqa: E402
from app.services.reminder_intents import (  # noqa: E402
    CREATABLE_INTENTS,
    INTENTS,
    allows_overdue,
    effective_intent,
)
from app.services.reminder_presets import PRESETS  # noqa: E402

IST = "Asia/Kolkata"
_checks = 0
_failures: list[str] = []


def check(label, ok, detail=""):
    global _checks
    _checks += 1
    if ok:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  — {detail}")
        _failures.append(label)


def utc(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


def rule(**fields) -> Reminder:
    """An unsaved reminder, the way the generator sees one."""
    r = Reminder()
    r.id = uuid.uuid4()
    r.title = fields.pop("title", "Thing")
    r.category = fields.pop("category", "personal")
    r.intent = fields.pop("intent", None)
    r.schedule_kind = fields.pop("schedule_kind", "once")
    r.rrule = fields.pop("rrule", None)
    r.due_date = fields.pop("due_date", None)
    r.warn_before_days = fields.pop("warn_before_days", [])
    r.follow_up_days = fields.pop("follow_up_days", None)
    r.lead_minutes = fields.pop("lead_minutes", 0)
    r.time_of_day = fields.pop("time_of_day", time(9, 0))
    r.timezone = IST
    r.notes = None
    r.amount = fields.pop("amount", None)
    r.currency = fields.pop("currency", None)
    r.reason = fields.pop("reason", None)
    r.instructions = fields.pop("instructions", None)
    assert not fields, fields
    return r


def moment(reminder, spec) -> Occurrence:
    o = Occurrence()
    o.id = uuid.uuid4()
    o.due_at = spec.due_at
    o.local_due_at = spec.local_due_at
    o.offset_days = spec.offset_days
    o.stage = spec.stage
    o.anchor_date = spec.anchor_date
    o.reminder = reminder
    return o


def amma(language="english") -> Person:
    p = Person()
    p.id = uuid.uuid4()
    p.name = "Amma"
    p.language = language
    p.email = "amma@example.test"
    return p


NOW = utc(2027, 1, 1, 0, 0)


# =================================================================== part 1


def test_registry():
    print("\n1. Intents")
    check("18 intents can be created", len(CREATABLE_INTENTS) == 18, CREATABLE_INTENTS)
    check("collect is Vasool's, not creatable", "collect" not in CREATABLE_INTENTS)
    missing = [k for k in CREATABLE_INTENTS if k not in intent_wording._LEAD]
    check("every creatable intent has wording", not missing, missing)
    info_only = {k for k, v in INTENTS.items() if not v.needs_answer}
    check(
        "information-only intents are the ones that need no reply",
        info_only == {"auto_debit", "expire", "depart", "celebrate", "mature", "deliver"},
        info_only,
    )
    no_overdue = {k for k in CREATABLE_INTENTS if not allows_overdue(k)}
    check(
        "no follow-ups for things that cannot be chased",
        {"take", "celebrate", "depart", "attend", "deliver", "auto_debit", "cancel", "expire", "mature"} <= no_overdue,
        no_overdue,
    )
    legacy = rule(category="medicine")
    check("an old medicine reminder reads as 'take'", effective_intent(legacy) == "take")
    legacy_bill = rule(category="bill")
    check("an old bill reminder reads as 'pay'", effective_intent(legacy_bill) == "pay")


def test_every_preset_generates():
    print("\n2. Every preset in the catalogue validates and generates")
    check("there are at least 180 presets", len(PRESETS) >= 180, len(PRESETS))
    ids = [p.id for p in PRESETS]
    check("preset ids are unique", len(ids) == len(set(ids)))
    bad: list[str] = []
    for p in PRESETS:
        try:
            due = date(2027, 2, 20) if p.schedule_kind in ("once", "expiry") else None
            hh, mm = (int(x) for x in p.time_of_day.split(":"))
            warn = check_schedule(
                p.schedule_kind, p.rrule, due, list(p.warn_before_days),
                follow_up_days=list(p.follow_up_days), lead_minutes=p.lead_minutes,
                intent=p.intent,
            )
            r = rule(
                title=p.label, category=p.category, intent=p.intent,
                schedule_kind=p.schedule_kind, rrule=p.rrule, due_date=due,
                warn_before_days=warn, follow_up_days=list(p.follow_up_days) or None,
                lead_minutes=p.lead_minutes, time_of_day=time(hh, mm),
            )
            specs = generate(r, horizon_days=400, now=NOW)
            if not specs:
                bad.append(f"{p.id}: generated nothing")
                continue
            stages = {s.stage for s in specs}
            if "due" not in stages:
                bad.append(f"{p.id}: no due-day moment")
            if "overdue" in stages and not allows_overdue(p.intent):
                bad.append(f"{p.id}: follow-ups on a '{p.intent}' reminder")
            if any(s.anchor_date is None for s in specs):
                bad.append(f"{p.id}: a moment with no anchor date")
            if p.intent not in CREATABLE_INTENTS:
                bad.append(f"{p.id}: intent {p.intent} not creatable")
            # And the wording builds for every stage it produces.
            for s in specs[:6]:
                intent_wording.lead_sentence(r, moment(r, s))
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{p.id}: {type(exc).__name__}: {exc}")
    check("all presets generate real moments", not bad, "; ".join(bad[:8]))

    must_have = {
        "birthday": "celebrate", "anniversary": "celebrate", "flight": "depart",
        "train": "depart", "fd_maturity": "mature", "auto_debit": "auto_debit",
        "expected_delivery": "deliver", "refund_followup": "follow_up",
        "subscription_cancel": "cancel", "medicine_refill": "refill",
        "ac_service": "service", "custom_once": "custom",
    }
    by_id = {p.id: p for p in PRESETS}
    wrong = [k for k, v in must_have.items() if k not in by_id or by_id[k].intent != v]
    check("the ten must-cover cases are present with the right intent", not wrong, wrong)


def test_once_with_lead_and_follow_ups():
    print("\n3. A one-time reminder: date, time, lead, warnings")
    # Doctor at 16:00 on 20 Feb, reminded the day before and an hour before.
    r = rule(intent="attend", schedule_kind="once", due_date=date(2027, 2, 20),
             time_of_day=time(16, 0), warn_before_days=[1], lead_minutes=60,
             title="Dr. Rao (cardiology)")
    specs = generate(r, horizon_days=90, now=NOW)
    check("two moments: day before and on the day", [s.stage for s in specs] == ["advance", "due"],
          [(s.stage, s.local_due_at) for s in specs])
    check("sent at 15:00, an hour before the 16:00 appointment",
          specs[-1].local_due_at == datetime(2027, 2, 20, 15, 0), specs[-1].local_due_at)
    check("both are about 20 Feb", {s.anchor_date for s in specs} == {date(2027, 2, 20)})
    text = intent_wording.lead_sentence(r, moment(r, specs[-1]))
    check("the message names the appointment's own time, 16:00", "at 16:00" in text, text)
    text = intent_wording.lead_sentence(r, moment(r, specs[0]))
    check("the day before says tomorrow", "tomorrow, 20 Feb 2027" in text, text)

    custom = rule(intent="custom", schedule_kind="once", due_date=date(2027, 1, 15),
                  time_of_day=time(18, 30), title="Collect the dry cleaning")
    specs = generate(custom, horizon_days=60, now=NOW)
    check("a custom reminder fires at its own date and time",
          len(specs) == 1 and specs[0].local_due_at == datetime(2027, 1, 15, 18, 30),
          [s.local_due_at for s in specs])
    check("its due moment carries no expiry offset", specs[0].offset_days is None)

    try:
        check_schedule("once", None, None, [])
        check("a one-time reminder without a date is refused", False)
    except ValueError:
        check("a one-time reminder without a date is refused", True)


def test_repeating_bill_moments():
    print("\n4. A monthly bill: warning, due day, bounded follow-ups")
    r = rule(intent="pay", category="bills", schedule_kind="repeating",
             rrule="FREQ=MONTHLY;BYMONTHDAY=5", warn_before_days=[2],
             follow_up_days=[3, 7], title="Electricity bill")
    specs = generate(r, horizon_days=60, now=NOW)
    jan = [s for s in specs if s.anchor_date == date(2027, 1, 5)]
    check("January has four moments", [s.local_due_at.day for s in jan] == [3, 5, 8, 12],
          [(s.stage, s.local_due_at) for s in jan])
    check("their stages", [s.stage for s in jan] == ["advance", "due", "overdue", "overdue"])
    check("February is separate", any(s.anchor_date == date(2027, 2, 5) for s in specs))

    adv = intent_wording.lead_sentence(r, moment(r, jan[0]))
    check("the warning says due in 2 days", "payment is due in 2 days, on 5 Jan 2027" in adv, adv)
    check("and never 'expires'", "expire" not in adv.lower(), adv)

    over = intent_wording.lead_sentence(r, moment(r, jan[2]))
    check("a follow-up is conditional", "If you have already paid" in over, over)
    check("it never claims non-payment",
          not any(w in over.lower() for w in ("not paid", "unpaid", "you have not", "failed to")), over)

    legacy = rule(category="bill", schedule_kind="repeating", rrule="FREQ=MONTHLY;BYMONTHDAY=5")
    old = generate(legacy, horizon_days=60, now=NOW)
    check("an old reminder with no warnings still makes one moment a month",
          [s.local_due_at.day for s in old] == [5, 5] and all(s.offset_days is None for s in old),
          [(s.local_due_at, s.offset_days) for s in old])

    try:
        check_schedule("repeating", "FREQ=DAILY", None, [2])
        check("a 2-day warning on a daily reminder is refused", False)
    except ValueError:
        check("a 2-day warning on a daily reminder is refused", True)
    try:
        check_schedule("repeating", "FREQ=WEEKLY", None, [], follow_up_days=[7], intent="pay")
        check("a 7-day follow-up on a weekly reminder is refused", False)
    except ValueError:
        check("a 7-day follow-up on a weekly reminder is refused", True)

    twice = rule(intent="take", category="medicine", schedule_kind="repeating",
                 rrule="FREQ=DAILY;BYHOUR=8,20;BYMINUTE=0", title="Metformin 500mg")
    specs = generate(twice, horizon_days=2, now=NOW)
    hours = sorted({s.local_due_at.hour for s in specs})
    check("twice-daily medicine fires at 08:00 and 20:00", hours == [8, 20], hours)


def test_expiry_with_follow_ups():
    print("\n5. An expiry: warnings, the day, and follow-ups after it")
    r = rule(intent="renew", category="documents", schedule_kind="expiry",
             due_date=date(2027, 12, 12), warn_before_days=[270, 90, 30, 0],
             follow_up_days=[7], title="Passport", reason="Allow time for the renewal process")
    specs = generate(r, horizon_days=400, now=NOW)
    check("four warnings and one follow-up",
          [s.stage for s in specs] == ["advance", "advance", "advance", "due", "overdue"],
          [s.stage for s in specs])
    check("all about 12 Dec 2027", {s.anchor_date for s in specs} == {date(2027, 12, 12)})
    text = intent_wording.lead_sentence(r, moment(r, specs[0]))
    check("the nine-month warning names the expiry date", "12 Dec 2027" in text, text)
    details = intent_wording.detail_lines(r)
    check("the reason is shown", "Why this reminder: Allow time for the renewal process" in details, details)

    try:
        check_schedule("expiry", None, date(2027, 3, 1), [7], follow_up_days=[3], intent="celebrate")
        check("follow-ups on a birthday are refused", False)
    except ValueError:
        check("follow-ups on a birthday are refused", True)
    try:
        check_schedule("once", None, date(2027, 3, 1), [], lead_minutes=1440)
        check("a lead of a whole day is refused", False)
    except ValueError:
        check("a lead of a whole day is refused", True)


def test_wording_rules():
    print("\n6. Wording rules")
    cancel = rule(intent="cancel", schedule_kind="expiry", due_date=date(2027, 1, 20),
                  warn_before_days=[3, 0], title="your streaming trial")
    for spec in generate(cancel, horizon_days=60, now=NOW):
        text = intent_wording.lead_sentence(cancel, moment(cancel, spec)).lower()
        check(f"cancellation ({spec.stage}) promises nothing about fees",
              not any(w in text for w in ("free", "without charge", "without being charged", "no fee")), text)

    rx = "1 tablet after dinner. Do not take with milk."
    med = rule(intent="take", category="medicine", schedule_kind="repeating",
               rrule="FREQ=DAILY", time_of_day=time(21, 0), title="Amlodipine 5mg",
               instructions="  " + rx + "  ")
    med.instructions = ReminderCreate.trimmed(med.instructions)
    spec = generate(med, horizon_days=2, now=NOW)[0]
    msg = message_builder.build(reminder=med, person=amma(), occurrence=moment(med, spec), channel="email")
    check("medicine instructions are shown word for word", f"Instructions: {rx}" in msg.body, msg.body)
    check("the dose is not rewritten or added to", msg.body.count("tablet") == 1, msg.body)

    sip = rule(intent="auto_debit", category="finance", schedule_kind="once",
               due_date=date(2027, 1, 5), amount=Decimal("5000"), currency="INR", title="Your SIP")
    spec = generate(sip, horizon_days=30, now=NOW)[0]
    msg = message_builder.build(reminder=sip, person=amma(), occurrence=moment(sip, spec), channel="email")
    check("an auto-debit notice states the amount", "Amount: ₹5,000" in msg.body, msg.body)
    check("an auto-debit notice asks for no reply", "No reply is needed." in msg.body, msg.body)
    check("it never says the debit happened", "debited." not in msg.body and "has been" not in msg.body, msg.body)

    parcel = rule(intent="deliver", schedule_kind="once", due_date=date(2027, 1, 8), title="Your Flipkart order")
    spec = generate(parcel, horizon_days=30, now=NOW)[0]
    text = intent_wording.lead_sentence(parcel, moment(parcel, spec))
    check("a delivery is 'expected', never 'delivered'", "expected to arrive" in text and "delivered" not in text, text)

    flight = rule(intent="depart", schedule_kind="once", due_date=date(2027, 1, 9),
                  time_of_day=time(6, 40), lead_minutes=180, title="6E 512 to Delhi")
    spec = [s for s in generate(flight, horizon_days=30, now=NOW) if s.stage == "due"][0]
    voice = message_builder.build_spoken(reminder=flight, person=amma(), occurrence=moment(flight, spec))
    check("a call opens with the departure and its real time", "departs today at 06:40" in voice.opening, voice.opening)
    tamil = message_builder.build_spoken(reminder=flight, person=amma("tamil"), occurrence=moment(flight, spec))
    check("a Tamil call says the departure and its real time in spoken Tamil",
          "06:40 மணிக்கு கிளம்புது" in tamil.opening and "இன்னைக்கு" in tamil.opening, tamil.opening)
    check("and the agent still has the full sentence", "departs today at 06:40" in tamil.facts, tamil.facts)


def test_schema():
    print("\n7. The API accepts the new fields")
    pid = uuid.uuid4()
    ok = ReminderCreate(person_id=pid, title="Car service", category="vehicle",
                        intent="service", schedule_kind="repeating",
                        rrule="FREQ=MONTHLY;INTERVAL=6;BYMONTHDAY=1", warn_before_days=[7],
                        follow_up_days=[14, 3, 3])
    check("an open category is accepted", ok.category == "vehicle")
    check("follow-ups are cleaned and sorted", ok.follow_up_days == [3, 14], ok.follow_up_days)

    bill = ReminderCreate(person_id=pid, title="Rent", category="bill", schedule_kind="repeating",
                          rrule="FREQ=MONTHLY;BYMONTHDAY=1", amount=Decimal("18000"))
    check("intent defaults from the category", bill.intent == "pay", bill.intent)
    check("an amount without a currency is INR", bill.currency == "INR", bill.currency)

    for bad, why in (
        ({"category": "Not A Category!"}, "a category that is not a slug"),
        ({"intent": "collect"}, "Vasool's intent through the Nudge API"),
        ({"intent": "celebrate", "follow_up_days": [3]}, "follow-ups on a birthday"),
        ({"currency": "rupees", "amount": 5}, "a currency that is not 3 letters"),
        ({"amount": -5}, "a negative amount"),
    ):
        try:
            ReminderCreate(person_id=pid, title="X", schedule_kind="once", due_date=date(2027, 3, 1), **bad)
            check(f"refused: {why}", False)
        except Exception:  # noqa: BLE001
            check(f"refused: {why}", True)


# =================================================================== part 2


class FakeChannel:
    def __init__(self, name):
        self.name = name
        self.provider = f"fake-{name}"
        self.sent = []

    def is_configured(self):
        return True

    async def send(self, *, person, reminder, occurrence, message):
        self.sent.append(message)
        return SendResult(status="sent", provider=self.provider, recipient=person.email,
                          provider_message_id=f"fake-{len(self.sent)}")

    async def send_plain(self, *, to_address, message, **_):
        return SendResult(status="sent", provider=self.provider, recipient=to_address)


def channels():
    return {
        "call": UnconfiguredChannel(name="call", provider="livekit-sip", reason="not in tests"),
        "whatsapp": UnconfiguredChannel(name="whatsapp", provider="meta-cloud", reason="not in tests"),
        "email": FakeChannel("email"),
    }


class Fixture:
    async def setup(self):
        suffix = uuid.uuid4().hex[:8]
        async with async_session_factory() as session:
            account = Account(name=f"Intent test {suffix}", slug=f"intent-test-{suffix}", platform="standalone")
            session.add(account)
            await session.flush()
            agent = Agent(account_id=account.id, type="nudge", name="Intents", slug=f"intents-{suffix}", is_active=True)
            session.add(agent)
            await session.flush()
            person = Person(agent_id=agent.id, name="Amma", email="amma@example.test", language="en",
                            timezone=IST, quiet_hours_start=time(23, 0), quiet_hours_end=time(5, 0),
                            consent_confirmed_at=datetime.now(timezone.utc), consent_confirmed_by="test-suite")
            session.add(person)
            await session.flush()
            self.account_id, self.agent_id, self.person_id = account.id, agent.id, person.id
            await session.commit()

    async def teardown(self):
        async with async_session_factory() as session:
            await session.execute(delete(Account).where(Account.id == self.account_id))
            await session.commit()

    async def reminder(self, **fields) -> Reminder:
        base = dict(agent_id=self.agent_id, person_id=self.person_id, title="Thing", category="personal",
                    schedule_kind="once", time_of_day=time(9, 0), timezone=IST, channel_ladder=["email"],
                    max_attempts=3, grace_minutes=120, is_paused=False, warn_before_days=[])
        base.update(fields)
        async with async_session_factory() as session:
            r = Reminder(**base)
            session.add(r)
            await session.commit()
            await session.refresh(r)
            return r


async def rows(reminder_id):
    async with async_session_factory() as session:
        result = await session.execute(
            select(Occurrence).where(Occurrence.reminder_id == reminder_id).order_by(Occurrence.due_at))
        return list(result.scalars().all())


async def test_done_closes_only_its_own_date(fx: Fixture):
    print("\n8. Paying one month closes that month only")
    r = await fx.reminder(title="Electricity bill", category="bills", intent="pay", schedule_kind="repeating",
                          rrule="FREQ=MONTHLY;BYMONTHDAY=5", warn_before_days=[2], follow_up_days=[3, 7])
    engine = ReminderEngine(channels=channels(), now_fn=lambda: NOW)
    written = await engine.generate_for(r, horizon_days=60, now=NOW)
    check("eight moments written for two months", written == 8, written)
    all_rows = await rows(r.id)
    check("each row stores its stage and date",
          all(o.stage and o.anchor_date for o in all_rows), [(o.stage, o.anchor_date) for o in all_rows])

    jan_due = next(o for o in all_rows if o.anchor_date == date(2027, 1, 5) and o.stage == "due")
    changed = await engine.mark_done(jan_due.id, channel="whatsapp")
    check("marking January paid works", changed)
    after = await rows(r.id)
    jan = [o for o in after if o.anchor_date == date(2027, 1, 5)]
    feb = [o for o in after if o.anchor_date == date(2027, 2, 5)]
    check("January's warning and follow-ups are closed",
          sorted(o.status for o in jan) == ["cancelled", "cancelled", "cancelled", "done"],
          [(o.stage, o.status) for o in jan])
    check("the reason says why", all("marked done" in (o.outcome_reason or "") for o in jan if o.status == "cancelled"))
    check("February is untouched", all(o.status == "scheduled" for o in feb) and len(feb) == 4,
          [(o.stage, o.status) for o in feb])

    again = await engine.mark_done(jan_due.id)
    check("a second tap changes nothing", again is False)


async def test_snooze_keeps_identity(fx: Fixture):
    print("\n9. A snoozed moment is the same moment, later")
    r = await fx.reminder(title="Passport", category="documents", intent="renew", schedule_kind="expiry",
                          due_date=date(2027, 3, 1), warn_before_days=[30, 0])
    engine = ReminderEngine(channels=channels(), now_fn=lambda: NOW)
    await engine.generate_for(r, horizon_days=90, now=NOW)
    first = (await rows(r.id))[0]
    await engine.snooze(first.id, until=first.due_at + timedelta(hours=2))
    replacement = [o for o in await rows(r.id) if o.status == "scheduled" and o.id != first.id][0]
    check("the replacement keeps its stage", replacement.stage == "advance", replacement.stage)
    check("and the date it is about", replacement.anchor_date == date(2027, 3, 1), replacement.anchor_date)


async def test_information_only_does_not_escalate(fx: Fixture):
    print("\n10. A birthday is delivered once, and silence is not chased")
    clock = utc(2027, 1, 20, 3, 31)  # 09:01 IST
    r = await fx.reminder(title="Priya's birthday", category="family", intent="celebrate",
                          schedule_kind="once", due_date=date(2027, 1, 20), time_of_day=time(9, 0),
                          channel_ladder=["email", "call"])
    engine = ReminderEngine(channels=channels(), now_fn=lambda: clock)
    await engine.generate_for(r, horizon_days=60, now=utc(2027, 1, 19))
    await engine.tick()
    row = (await rows(r.id))[0]
    check("it was sent", row.status == "sent", (row.status, row.outcome_reason))
    check("no follow-up attempt is scheduled", row.next_attempt_at is None, row.next_attempt_at)
    check("the log says no reply is expected or assumed",
          "no reply is expected and none is assumed" in (row.outcome_reason or ""), row.outcome_reason)

    clock2 = utc(2027, 1, 21, 3, 31)
    bill = await fx.reminder(title="Water bill", category="bills", intent="pay", schedule_kind="once",
                             due_date=date(2027, 1, 21), time_of_day=time(9, 0), channel_ladder=["email", "call"])
    engine2 = ReminderEngine(channels=channels(), now_fn=lambda: clock2)
    await engine2.generate_for(bill, horizon_days=60, now=utc(2027, 1, 20))
    await engine2.tick()
    row = (await rows(bill.id))[0]
    check("a bill does wait for a reply", row.next_attempt_at is not None, row.next_attempt_at)


async def test_vasool_untouched(fx: Fixture):
    print("\n11. Vasool chases are left to plan their own steps")
    from app.models.invoice import Invoice
    from app.models.customer import Customer
    r = await fx.reminder(title="Invoice INV-1", category="business", intent="collect", schedule_kind="expiry",
                          due_date=date(2027, 1, 10), warn_before_days=[3, -7])
    async with async_session_factory() as session:
        customer = Customer(agent_id=fx.agent_id, person_id=fx.person_id)
        session.add(customer)
        await session.flush()
        session.add(Invoice(agent_id=fx.agent_id, customer_id=customer.id, number="INV-1",
                            amount=Decimal("4500"), issued_on=date(2027, 1, 1), due_on=date(2027, 1, 10),
                            reminder_id=r.id))
        await session.commit()
    engine = ReminderEngine(channels=channels(), now_fn=lambda: NOW)
    await engine.top_up(horizon_days=60, now=NOW)
    check("the nightly top-up writes nothing for a chase", len(await rows(r.id)) == 0)


async def test_api(fx: Fixture):
    print("\n12. Over HTTP: create, edit, and the catalogue")
    from types import SimpleNamespace
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.middleware.auth import get_current_user
    from app.routes.reminders import router

    app = FastAPI()
    app.include_router(router)
    owner = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=fx.account_id,
                            email="owner@example.test")
    app.dependency_overrides[get_current_user] = lambda: owner

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        r = await client.get("/api/v1/reminder-catalogue")
        body = r.json()
        check("the catalogue loads", r.status_code == 200, r.text[:200])
        check("it lists the presets and intents",
              len(body.get("presets", [])) >= 180 and len(body.get("intents", [])) == 18,
              (len(body.get("presets", [])), len(body.get("intents", []))))
        flight = next(p for p in body["presets"] if p["id"] == "flight")
        check("a preset says which fields to show", "lead_minutes" in flight["fields"], flight["fields"])

        due = (datetime.now(timezone.utc) + timedelta(days=20)).date()
        r = await client.post(f"/api/v1/agents/{fx.agent_id}/reminders", json={
            "person_id": str(fx.person_id), "title": "Electricity bill", "category": "bills",
            "intent": "pay", "schedule_kind": "once", "due_date": due.isoformat(),
            "time_of_day": "09:00", "warn_before_days": [2], "follow_up_days": [3, 7],
            "amount": "2350.50", "reason": "Avoid a disconnection", "channel_ladder": ["email"],
        })
        data = r.json()
        check("a reminder with the new fields is created", r.status_code == 201, r.text[:300])
        rem = data.get("reminder", {})
        check("it comes back with them",
              rem.get("intent") == "pay" and rem.get("currency") == "INR"
              and rem.get("follow_up_days") == [3, 7] and rem.get("effective_intent") == "pay", rem)
        check("four moments were written", data.get("occurrences_created") == 4, data.get("occurrences_created"))
        check("the schedule reads in plain words",
              "Once on" in data.get("schedule", "") and "2 follow-ups" in data.get("schedule", ""),
              data.get("schedule"))
        rid = rem.get("id")

        r = await client.patch(f"/api/v1/agents/{fx.agent_id}/reminders/{rid}", json={"intent": "celebrate"})
        check("changing to an intent that cannot have follow-ups is refused", r.status_code == 422, r.text[:200])

        r = await client.patch(f"/api/v1/agents/{fx.agent_id}/reminders/{rid}", json={"follow_up_days": [5]})
        check("editing follow-ups regenerates the moments",
              r.status_code == 200 and r.json().get("schedule_changed") is True, r.text[:300])

        r = await client.post(f"/api/v1/agents/{fx.agent_id}/reminders", json={
            "person_id": str(fx.person_id), "title": "BP tablet", "category": "medicine",
            "schedule_kind": "repeating", "rrule": "FREQ=DAILY", "time_of_day": "21:00",
            "channel_ladder": ["email"],
        })
        check("an old-style request still works", r.status_code == 201, r.text[:200])
        check("and gets the intent its category always meant",
              r.json().get("reminder", {}).get("intent") == "take", r.json().get("reminder", {}).get("intent"))


async def main() -> int:
    test_registry()
    test_every_preset_generates()
    test_once_with_lead_and_follow_ups()
    test_repeating_bill_moments()
    test_expiry_with_follow_ups()
    test_wording_rules()
    test_schema()

    fx = Fixture()
    await fx.setup()
    try:
        for test in (test_done_closes_only_its_own_date, test_snooze_keeps_identity,
                     test_information_only_does_not_escalate, test_vasool_untouched, test_api):
            try:
                await test(fx)
            except Exception as exc:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                check(f"{test.__name__} ran", False, f"{type(exc).__name__}: {exc}")
    finally:
        await fx.teardown()

    print("\n" + "=" * 70)
    if _failures:
        print(f"{_checks - len(_failures)}/{_checks} checks passed, {len(_failures)} failed:")
        for f in _failures:
            print(f"  - {f}")
        print("=" * 70)
        return 1
    print(f"{_checks}/{_checks} checks passed")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
