"""
Integration tests for the reminder engine's three loops.

These need the real database — the behaviour being tested *is* database
behaviour. Double sending is prevented by a row lock, idempotent generation by
a unique index, and neither can be proven against a fake session.

Run (with the local stack up):

    docker compose up -d postgres redis
    python -m alembic upgrade head
    python test_reminder_engine.py

No mail server is needed: the channels are fakes that record what they were
asked to send. That is deliberate beyond convenience — it means the ladder,
the attempt cap and the failure path can all be tested without anybody's inbox
being involved.

Everything is created under a throwaway account and deleted at the end, so this
is safe to run against a development database with real data in it.

What is covered, and why:

    double sending      two workers, one row. The plan's second trap, and the
                        reason the claim lock exists.
    restart safety      a tick immediately after a tick must send nothing
    catching up         a three-hour-late reminder is marked missed, not fired
    quiet hours         enforced in the sending path, not the UI
    the ladder          unconfigured channels are skipped and recorded
    send failures       climb immediately rather than waiting for the ladder
    the attempt cap     three attempts, then stop and hand back
    idempotent top-up   re-running the nightly job writes nothing new
    snooze              moves tonight without moving next month
    opt-out             absolute, checked before anything else
    stale claims        a crash between claim and send is recoverable
"""

import asyncio
import os
import sys
import uuid
from datetime import datetime, time, timedelta, timezone

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
os.environ.setdefault("SECRET_KEY", "test-secret-for-token-signing")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key-not-used")
# The project's .env turns SQL echo on, which buries the test output in
# statements. An environment variable overrides the .env file, so this stays
# quiet without anybody editing their local configuration.
os.environ["DEBUG"] = "false"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import delete, func, select, update  # noqa: E402

from app.database import async_session_factory  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.delivery import Delivery  # noqa: E402
from app.models.occurrence import Occurrence  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.reminder import Reminder  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.channel_setting import ChannelSetting  # noqa: E402
from app.services.agent_retirement import CANCEL_REASON, retire_agent  # noqa: E402
from app.services.channels.base import SendResult, UnconfiguredChannel  # noqa: E402
from app.services.channels.sms import SmsChannel  # noqa: E402
from app.services.reminder_engine import ReminderEngine  # noqa: E402

IST = "Asia/Kolkata"

_failures: list[str] = []
_checks = 0


def check(label: str, actual, expected) -> None:
    global _checks
    _checks += 1
    if actual == expected:
        print(f"  ok    {label}")
    else:
        print(f"  FAIL  {label}\n          expected: {expected!r}\n          actual:   {actual!r}")
        _failures.append(label)


def check_true(label: str, value) -> None:
    check(label, bool(value), True)


def utc(y, mo, d, h=0, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


# The latest moment any test here sets its fake clock to. The suite uses two,
# 10 Nov 10:00 and 10 Nov 18:00; a tick can only claim rows already due, so
# nothing due after this can affect a run. Occurrences dated 11 November appear
# in these tests as *due dates*, never as a clock — keep this to the clocks.
LATEST_FAKE_CLOCK = utc(2026, 11, 10, 18, 0)


async def stray_due_rows() -> list[tuple[str, datetime]]:
    """
    Scheduled occurrences already due at the suite's fake clock.

    The problem this catches: `tick()` takes no account filter, and it should
    not — a real tick has to see every row that is due. But the checks below
    read the tick's totals (`stats.claimed`, `channels["email"].sent`), so any
    row left in the database and due before the fake clock is claimed and sent
    by the suite's own tick and counted alongside the test's own row.

    One stray row from an interrupted run is enough, and the suite then fails
    on exactly two checks in test_quiet_hours — "the row was claimed" and
    "nothing was sent" — which reads like a race between workers and is not
    one. It passes again as soon as the row is gone, which makes it look
    intermittent. Naming it at startup costs one query and saves that hunt.
    """
    async with async_session_factory() as session:
        result = await session.execute(
            select(Occurrence.id, Occurrence.due_at)
            .where(
                Occurrence.status == "scheduled",
                Occurrence.due_at <= LATEST_FAKE_CLOCK,
            )
            .order_by(Occurrence.due_at)
            .limit(10)
        )
        return [(str(row[0]), row[1]) for row in result.all()]


# ----------------------------------------------------------------
# Fake channels
# ----------------------------------------------------------------


class FakeChannel:
    """A channel that records instead of sending."""

    def __init__(self, name: str, *, fail: bool = False) -> None:
        self.name = name
        self.provider = f"fake-{name}"
        self.fail = fail
        self.sent: list[dict] = []

    def is_configured(self) -> bool:
        return True

    async def send(self, *, person, reminder, occurrence, message) -> SendResult:
        self.sent.append(
            {
                "occurrence_id": occurrence.id,
                "to": person.name,
                "subject": message.subject,
                "body": message.body,
            }
        )
        if self.fail:
            return SendResult.failed(self.provider, "fake failure", recipient=person.name)
        return SendResult(
            status="sent",
            provider=self.provider,
            recipient=person.email or person.phone,
            provider_message_id=f"fake-{len(self.sent)}",
        )

    async def send_plain(self, *, to_address: str, message, **_ignored) -> SendResult:
        self.sent.append({"to": to_address, "subject": message.subject, "plain": True})
        return SendResult(status="sent", provider=self.provider, recipient=to_address)


def fake_channels(*, email_fails: bool = False) -> dict:
    """
    A channel map mirroring phase 1's real shape, with the sends faked.

    'call' stays unconfigured on purpose: that is the state the platform is
    genuinely in until the telephony KYC lands, and the ladder has to behave
    correctly in it.
    """
    return {
        "call": UnconfiguredChannel(
            name="call", provider="livekit-sip", reason="Not configured in phase 1."
        ),
        "whatsapp": FakeChannel("whatsapp"),
        "email": FakeChannel("email", fail=email_fails),
        "sms": SmsChannel(),
    }


# ----------------------------------------------------------------
# Fixtures
# ----------------------------------------------------------------


class Fixture:
    """A throwaway account, agent and person for one test run."""

    def __init__(self) -> None:
        self.account_id: uuid.UUID | None = None
        self.agent_id: uuid.UUID | None = None
        self.person_id: uuid.UUID | None = None

    async def setup(self) -> None:
        suffix = uuid.uuid4().hex[:8]
        async with async_session_factory() as session:
            account = Account(
                name=f"Engine test {suffix}",
                slug=f"engine-test-{suffix}",
                platform="standalone",
            )
            session.add(account)
            await session.flush()

            agent = Agent(
                account_id=account.id,
                type="nudge",
                name="Test reminders",
                slug=f"test-reminders-{suffix}",
                is_active=True,
            )
            session.add(agent)
            await session.flush()

            person = Person(
                agent_id=agent.id,
                name="Amma",
                email="amma@example.test",
                phone="+919000000000",
                whatsapp="+919000000000",
                language="ta",
                timezone=IST,
                quiet_hours_start=time(22, 0),
                quiet_hours_end=time(7, 0),
                consent_confirmed_at=datetime.now(timezone.utc),
                consent_confirmed_by="test-suite",
            )
            session.add(person)
            await session.flush()

            self.account_id = account.id
            self.agent_id = agent.id
            self.person_id = person.id
            await session.commit()

    async def teardown(self) -> None:
        """Delete the account; every table below it cascades."""
        if self.account_id is None:
            return
        async with async_session_factory() as session:
            await session.execute(delete(Account).where(Account.id == self.account_id))
            await session.commit()

    async def make_reminder(self, **overrides) -> uuid.UUID:
        fields = {
            "agent_id": self.agent_id,
            "person_id": self.person_id,
            "title": "BP tablet",
            "category": "medicine",
            "schedule_kind": "repeating",
            "rrule": "FREQ=DAILY",
            "time_of_day": time(21, 0),
            "timezone": IST,
            "channel_ladder": ["email"],
            "max_attempts": 3,
            "grace_minutes": 120,
            "is_paused": False,
            "warn_before_days": [],
        }
        fields.update(overrides)
        async with async_session_factory() as session:
            reminder = Reminder(**fields)
            session.add(reminder)
            await session.flush()
            reminder_id = reminder.id
            await session.commit()
        return reminder_id

    async def make_occurrence(
        self, reminder_id: uuid.UUID, due_at: datetime, **overrides
    ) -> uuid.UUID:
        from app.services.timekeeping import to_local

        fields = {
            "reminder_id": reminder_id,
            "due_at": due_at,
            "local_due_at": to_local(due_at, IST),
            "status": "scheduled",
            "attempt_no": 0,
            "attempts_made": 0,
        }
        fields.update(overrides)
        async with async_session_factory() as session:
            occurrence = Occurrence(**fields)
            session.add(occurrence)
            await session.flush()
            occurrence_id = occurrence.id
            await session.commit()
        return occurrence_id


# ----------------------------------------------------------------
# Inspection helpers
# ----------------------------------------------------------------


async def get_occurrence(occurrence_id) -> Occurrence:
    async with async_session_factory() as session:
        result = await session.execute(
            select(Occurrence).where(Occurrence.id == occurrence_id)
        )
        return result.scalar_one()


async def find_occurrence(occurrence_id) -> Occurrence | None:
    """Like get_occurrence, but for checking a row is gone rather than reading it."""
    async with async_session_factory() as session:
        result = await session.execute(
            select(Occurrence).where(Occurrence.id == occurrence_id)
        )
        return result.scalar_one_or_none()


async def deliveries_for(occurrence_id) -> list[Delivery]:
    async with async_session_factory() as session:
        result = await session.execute(
            select(Delivery)
            .where(Delivery.occurrence_id == occurrence_id)
            .order_by(Delivery.created_at, Delivery.attempt_no)
        )
        return list(result.scalars().all())


async def count_occurrences(reminder_id) -> int:
    async with async_session_factory() as session:
        result = await session.execute(
            select(func.count())
            .select_from(Occurrence)
            .where(Occurrence.reminder_id == reminder_id)
        )
        return result.scalar_one()


# ----------------------------------------------------------------
# 1. Double sending
# ----------------------------------------------------------------


async def test_no_double_send(fx: Fixture) -> None:
    print("\n1. Double sending - two workers, one row")

    reminder_id = await fx.make_reminder(channel_ladder=["email"])
    now = utc(2026, 11, 10, 10, 0)  # 15:30 IST, nowhere near quiet hours
    occurrence_id = await fx.make_occurrence(
        reminder_id, now - timedelta(minutes=1)
    )

    # Two engines with their own channel maps, as two worker processes would
    # have. They run at the same instant against the same row.
    channels_a = fake_channels()
    channels_b = fake_channels()
    engine_a = ReminderEngine(channels=channels_a, now_fn=lambda: now)
    engine_b = ReminderEngine(channels=channels_b, now_fn=lambda: now)

    stats_a, stats_b = await asyncio.gather(engine_a.tick(), engine_b.tick())

    total_claimed = stats_a.claimed + stats_b.claimed
    total_sent = len(channels_a["email"].sent) + len(channels_b["email"].sent)

    check("exactly one worker claimed the row", total_claimed, 1)
    check("exactly one message was sent", total_sent, 1)

    rows = await deliveries_for(occurrence_id)
    check("and exactly one delivery was logged", len(rows), 1)

    occurrence = await get_occurrence(occurrence_id)
    check("the occurrence is now sent", occurrence.status, "sent")
    check("one attempt was recorded", occurrence.attempts_made, 1)

    print("\n   A restart at the wrong second")
    # The harder case the status column exists for: a second tick immediately
    # after the first, as a restarting process would do. The row is no longer
    # 'scheduled', so it cannot be picked up again.
    channels_c = fake_channels()
    engine_c = ReminderEngine(channels=channels_c, now_fn=lambda: now)
    stats_c = await engine_c.tick()

    check("a tick straight after a tick claims nothing", stats_c.claimed, 0)
    check("and sends nothing", len(channels_c["email"].sent), 0)
    check("still only one delivery on record", len(await deliveries_for(occurrence_id)), 1)


# ----------------------------------------------------------------
# 2. Catching up after downtime
# ----------------------------------------------------------------


async def test_grace_window(fx: Fixture) -> None:
    print("\n2. Catching up after downtime - the grace window")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder(grace_minutes=120)

    # Three hours late, with a two-hour grace window. "Time for your tablet"
    # at three hours past the hour is not a reminder, it is a confusion - so
    # it is marked missed instead of sent.
    late_id = await fx.make_occurrence(reminder_id, now - timedelta(hours=3))
    # Half an hour late, well inside the window: still worth sending.
    fresh_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=30))

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()

    check("both rows were claimed", stats.claimed, 2)
    check("one was sent", stats.sent, 1)
    check("one was marked missed", stats.missed, 1)

    late = await get_occurrence(late_id)
    fresh = await get_occurrence(fresh_id)

    check("the three-hour-late one is missed", late.status, "missed")
    check_true(
        "and says why, in a sentence",
        "only sent up to 120 minutes late" in (late.outcome_reason or "")
        and "after it was due" in (late.outcome_reason or ""),
    )
    check("nothing was sent for it", len(await deliveries_for(late_id)), 0)

    check("the half-hour-late one was sent", fresh.status, "sent")
    check("exactly one message went out in total", len(channels["email"].sent), 1)


# ----------------------------------------------------------------
# 3. Quiet hours
# ----------------------------------------------------------------


async def test_quiet_hours(fx: Fixture) -> None:
    print("\n3. Quiet hours - enforced in the sending path")

    # 18:00 UTC is 23:30 IST: inside the person's 22:00-07:00 quiet hours.
    now = utc(2026, 11, 10, 18, 0)
    reminder_id = await fx.make_reminder()
    occurrence_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()

    check("the row was claimed", stats.claimed, 1)
    check("and deferred rather than sent", stats.deferred, 1)
    check("nothing was sent", len(channels["email"].sent), 0)

    occurrence = await get_occurrence(occurrence_id)
    check("it is scheduled again", occurrence.status, "scheduled")
    check("and no longer claimed", occurrence.claimed_at, None)

    # due_at is moved rather than the send merely being deferred, which is
    # what keeps the grace window honest: at 07:00 this is on time for 07:00,
    # not nine hours late for 23:30.
    check(
        "it now falls at 07:00 the next morning, local",
        occurrence.local_due_at,
        datetime(2026, 11, 11, 7, 0),
    )
    check(
        "which is 01:30 UTC",
        occurrence.due_at,
        utc(2026, 11, 11, 1, 30),
    )

    print("\n   And it goes out when quiet hours end")
    morning = utc(2026, 11, 11, 1, 31)
    engine = ReminderEngine(channels=channels, now_fn=lambda: morning)
    stats = await engine.tick()

    check("it is sent at 07:00 local", stats.sent, 1)
    occurrence = await get_occurrence(occurrence_id)
    check("the occurrence is sent", occurrence.status, "sent")
    check(
        "and was not marked late, because due_at moved with it",
        occurrence.outcome_reason,
        None,
    )


# ----------------------------------------------------------------
# 4. The escalation ladder
# ----------------------------------------------------------------


async def test_ladder_skips_unconfigured(fx: Fixture) -> None:
    print("\n4. The ladder - unconfigured rungs are skipped and recorded")

    now = utc(2026, 11, 10, 10, 0)
    # The ladder a medicine reminder should really have. Calling is not built
    # until phase 3, so it must fall through to WhatsApp without anybody
    # editing the reminder.
    reminder_id = await fx.make_reminder(channel_ladder=["call", "whatsapp"])
    occurrence_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    await engine.tick()

    rows = await deliveries_for(occurrence_id)
    check("two rungs are on record", len(rows), 2)
    check("the first is a skipped call", (rows[0].channel, rows[0].status), ("call", "skipped"))
    # The reason the adapter gave, stored verbatim. This is what makes a
    # 'missed' honest: the dashboard can say why nothing reached the person
    # instead of showing a bare status.
    check("with the adapter's reason recorded", rows[0].error, "Not configured in phase 1.")
    check("and the provider it would have used", rows[0].provider, "livekit-sip")
    check("the second is a sent WhatsApp", (rows[1].channel, rows[1].status), ("whatsapp", "sent"))

    occurrence = await get_occurrence(occurrence_id)
    check("the ladder position is rung 1", occurrence.attempt_no, 1)
    # The distinction attempts_made exists for: walking past a channel that
    # does not exist is not a contact attempt, and counting it as one would
    # silently shorten every ladder until phase 4.
    check("but only one contact attempt was made", occurrence.attempts_made, 1)


async def test_escalation_climbs(fx: Fixture) -> None:
    print("\n5. Escalation - no answer climbs to the next rung")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder(channel_ladder=["whatsapp", "email"])
    occurrence_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    await engine.tick()

    occurrence = await get_occurrence(occurrence_id)
    check("WhatsApp went first", len(channels["whatsapp"].sent), 1)
    check("email has not been used", len(channels["email"].sent), 0)
    check_true("and a time to look again was set", occurrence.next_attempt_at is not None)

    # Half an hour later, still no answer.
    later = now + timedelta(minutes=31)
    engine = ReminderEngine(channels=channels, now_fn=lambda: later)
    stats = await engine.escalate()

    check("the escalation loop picked it up", stats.claimed, 1)
    check("and sent the next rung", stats.sent, 1)
    check("by email", len(channels["email"].sent), 1)

    occurrence = await get_occurrence(occurrence_id)
    check("the ladder position is rung 1", occurrence.attempt_no, 1)
    check("two contact attempts have now been made", occurrence.attempts_made, 2)
    check("and it is still waiting for an answer", occurrence.status, "sent")

    print("\n   And when the ladder runs out, it is missed - never 'sent'")
    last = later + timedelta(minutes=31)
    engine = ReminderEngine(channels=channels, now_fn=lambda: last)
    stats = await engine.escalate()

    check("it is marked missed", stats.missed, 1)
    occurrence = await get_occurrence(occurrence_id)
    check("the occurrence status is missed", occurrence.status, "missed")
    check_true("with a reason a person can act on", bool(occurrence.outcome_reason))
    check("and nothing further is scheduled", occurrence.next_attempt_at, None)


async def test_send_failure_climbs_immediately(fx: Fixture) -> None:
    print("\n6. A send failure climbs at once, it does not wait")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder(channel_ladder=["email", "whatsapp"])
    occurrence_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    # Email is broken. The ladder's waits exist for silence, not for a broken
    # mail server - so the next rung is tried in the same pass rather than
    # half an hour later.
    channels = fake_channels(email_fails=True)
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()

    check("it still went out", stats.sent, 1)
    rows = await deliveries_for(occurrence_id)
    check("two attempts are on record", len(rows), 2)
    check("the email failed", (rows[0].channel, rows[0].status), ("email", "failed"))
    check("WhatsApp succeeded", (rows[1].channel, rows[1].status), ("whatsapp", "sent"))

    occurrence = await get_occurrence(occurrence_id)
    check("both count as contact attempts", occurrence.attempts_made, 2)
    check("and it is waiting for an answer", occurrence.status, "sent")


async def test_attempt_cap(fx: Fixture) -> None:
    print("\n7. The attempt cap - it never chases forever")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder(
        channel_ladder=["whatsapp", "email"], max_attempts=1
    )
    occurrence_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    await engine.tick()

    occurrence = await get_occurrence(occurrence_id)
    check("one attempt was made", occurrence.attempts_made, 1)

    later = now + timedelta(minutes=31)
    engine = ReminderEngine(channels=channels, now_fn=lambda: later)
    stats = await engine.escalate()

    check("escalation stops at the cap", stats.missed, 1)
    check("and does not send again", len(channels["email"].sent), 0)

    occurrence = await get_occurrence(occurrence_id)
    check("the occurrence is missed", occurrence.status, "missed")
    check_true("saying it hit the limit", "limit" in (occurrence.outcome_reason or ""))


# ----------------------------------------------------------------
# 8. The nightly top-up
# ----------------------------------------------------------------


async def test_top_up_is_idempotent(fx: Fixture) -> None:
    print("\n8. The nightly top-up - safe to re-run")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder(rrule="FREQ=DAILY", time_of_day=time(9, 0))

    async with async_session_factory() as session:
        reminder = (
            await session.execute(select(Reminder).where(Reminder.id == reminder_id))
        ).scalar_one()

    engine = ReminderEngine(channels=fake_channels(), now_fn=lambda: now)

    first = await engine.generate_for(reminder, horizon_days=30, now=now)
    check("a month of daily reminders is generated", first, 30)

    # The property that makes the nightly loop need no cursor and no
    # bookkeeping: the unique index rejects what already exists, so running it
    # again writes nothing rather than duplicating a month of reminders.
    second = await engine.generate_for(reminder, horizon_days=30, now=now)
    check("running it again writes nothing new", second, 0)
    check("and the total is unchanged", await count_occurrences(reminder_id), 30)

    print("\n   Extending the horizon adds only the new days")
    third = await engine.generate_for(reminder, horizon_days=40, now=now)
    check("ten more days means ten more rows", third, 10)
    check("for forty in total", await count_occurrences(reminder_id), 40)


# ----------------------------------------------------------------
# 9. Snooze
# ----------------------------------------------------------------


async def test_snooze_does_not_move_the_rule(fx: Fixture) -> None:
    print("\n9. Snooze - moves tonight without moving next month")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder(rrule="FREQ=DAILY", time_of_day=time(9, 0))

    async with async_session_factory() as session:
        reminder = (
            await session.execute(select(Reminder).where(Reminder.id == reminder_id))
        ).scalar_one()
        original_rrule = reminder.rrule
        original_time = reminder.time_of_day

    engine = ReminderEngine(channels=fake_channels(), now_fn=lambda: now)
    await engine.generate_for(reminder, horizon_days=7, now=now)
    before = await count_occurrences(reminder_id)

    async with async_session_factory() as session:
        first = (
            await session.execute(
                select(Occurrence)
                .where(Occurrence.reminder_id == reminder_id)
                .order_by(Occurrence.due_at)
                .limit(1)
            )
        ).scalar_one()
        first_id = first.id

    until = now + timedelta(hours=2)
    result = await engine.snooze(first_id, until=until, channel="email")

    check("the snooze reports the new time", result, until)

    snoozed = await get_occurrence(first_id)
    check("the original occurrence is snoozed", snoozed.status, "snoozed")
    check("and records when to", snoozed.snoozed_until, until)
    check("and how the answer arrived", snoozed.answer_channel, "email")

    check("one new occurrence was written", await count_occurrences(reminder_id), before + 1)

    # The whole reason there are two tables. If snoozing edited the rule, or
    # edited due_at in place, "remind me in two hours" tonight would quietly
    # rewrite every future reminder.
    async with async_session_factory() as session:
        reminder = (
            await session.execute(select(Reminder).where(Reminder.id == reminder_id))
        ).scalar_one()
    check("the repeat rule is untouched", reminder.rrule, original_rrule)
    check("and so is its time of day", reminder.time_of_day, original_time)

    print("\n   And the new occurrence fires at the snoozed time")
    engine = ReminderEngine(
        channels=fake_channels(), now_fn=lambda: until + timedelta(minutes=1)
    )
    stats = await engine.tick()
    check("exactly one reminder was due", stats.sent, 1)

    print("\n   Answers are idempotent")
    second_occurrence = await get_occurrence(first_id)
    check("a snoozed occurrence cannot be snoozed again",
          await engine.snooze(first_id, until=until + timedelta(hours=1)), None)
    check("nor marked done", await engine.mark_done(first_id), False)
    check("and its status is unchanged", second_occurrence.status, "snoozed")


async def test_mark_done_is_idempotent(fx: Fixture) -> None:
    print("\n10. Marking done twice means the same as once")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder()
    occurrence_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    engine = ReminderEngine(channels=fake_channels(), now_fn=lambda: now)

    # A link in an email can be clicked twice, prefetched by a mail client, or
    # followed after the person already said "done" on the call.
    check("the first answer closes it", await engine.mark_done(occurrence_id, channel="email"), True)
    check("the second reports no change", await engine.mark_done(occurrence_id, channel="email"), False)

    occurrence = await get_occurrence(occurrence_id)
    check("it is done", occurrence.status, "done")
    check("and the channel was recorded", occurrence.answer_channel, "email")

    print("\n   A closed reminder is never sent")
    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()
    check("the tick does not claim it", stats.claimed, 0)
    check("and nothing is sent", len(channels["email"].sent), 0)


# ----------------------------------------------------------------
# 11. Opt-out
# ----------------------------------------------------------------


async def test_opt_out_is_absolute(fx: Fixture) -> None:
    print("\n11. Opt-out - checked before anything else")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder()
    occurrence_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    async with async_session_factory() as session:
        await session.execute(
            update(Person)
            .where(Person.id == fx.person_id)
            .values(opted_out_at=now, opt_out_reason="Replied STOP")
        )
        await session.commit()

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()

    check("the occurrence is cancelled", stats.cancelled, 1)
    check("nothing was sent", len(channels["email"].sent), 0)
    check("and no delivery was attempted", len(await deliveries_for(occurrence_id)), 0)

    occurrence = await get_occurrence(occurrence_id)
    check("the status is cancelled, not missed", occurrence.status, "cancelled")
    check_true("and says the person opted out", "opted out" in (occurrence.outcome_reason or ""))

    # Put it back so later tests in this fixture are unaffected.
    async with async_session_factory() as session:
        await session.execute(
            update(Person)
            .where(Person.id == fx.person_id)
            .values(opted_out_at=None, opt_out_reason=None)
        )
        await session.commit()


# ----------------------------------------------------------------
# 12. Stale claims
# ----------------------------------------------------------------


async def test_stale_claims_recovered(fx: Fixture) -> None:
    print("\n12. A crash between claim and send is recoverable")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder()

    # Exactly the state a process that died mid-send leaves behind. No loop
    # looks at 'claimed', so without recovery this reminder would never happen
    # and nothing would ever report it - the quietest version of the plan's
    # "scheduler dies silently".
    occurrence_id = await fx.make_occurrence(
        reminder_id,
        now - timedelta(minutes=20),
        status="claimed",
        claimed_at=now - timedelta(minutes=20),
    )

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()

    check("the stale claim was handed back", stats.recovered, 1)
    check("and then claimed properly", stats.claimed, 1)
    check("and sent", stats.sent, 1)

    occurrence = await get_occurrence(occurrence_id)
    check("the occurrence is sent", occurrence.status, "sent")

    print("\n   A claim that is still fresh is left alone")
    fresh_id = await fx.make_occurrence(
        reminder_id,
        now - timedelta(minutes=1),
        status="claimed",
        claimed_at=now - timedelta(seconds=30),
    )
    engine = ReminderEngine(channels=fake_channels(), now_fn=lambda: now)
    stats = await engine.tick()
    check("nothing was recovered", stats.recovered, 0)
    fresh = await get_occurrence(fresh_id)
    check("and it is still claimed by its worker", fresh.status, "claimed")


# ----------------------------------------------------------------
# 13. Paused reminders
# ----------------------------------------------------------------


async def test_paused_reminders_are_not_claimed(fx: Fixture) -> None:
    print("\n13. A paused reminder is never claimed")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder(is_paused=True)
    await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()

    # Filtered in the claim query rather than unwound afterwards: a paused
    # reminder's rows are never touched, so there is nothing to put back.
    check("nothing was claimed", stats.claimed, 0)
    check("and nothing was sent", len(channels["email"].sent), 0)


# ----------------------------------------------------------------
# 14. Editing a schedule
# ----------------------------------------------------------------


async def test_editing_a_schedule_spares_history(fx: Fixture) -> None:
    print("\n14. Editing a schedule rebuilds the future, not the past")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder()

    # One that already went out, and two still ahead.
    sent_id = await fx.make_occurrence(
        reminder_id,
        now - timedelta(days=1),
        status="sent",
        sent_at=now - timedelta(days=1),
        attempts_made=1,
    )
    ahead_one = await fx.make_occurrence(reminder_id, now + timedelta(days=1))
    ahead_two = await fx.make_occurrence(reminder_id, now + timedelta(days=2))

    # What the PATCH route does when the schedule moves: drop future
    # scheduled/claimed rows, clear the generation watermark, regenerate.
    async with async_session_factory() as session:
        doomed = await session.execute(
            select(Occurrence).where(
                Occurrence.reminder_id == reminder_id,
                Occurrence.due_at > now,
                Occurrence.status.in_(["scheduled", "claimed"]),
            )
        )
        cancelled = 0
        for occurrence in doomed.scalars().all():
            await session.delete(occurrence)
            cancelled += 1

        reminder = await session.get(Reminder, reminder_id)
        reminder.rrule = "FREQ=WEEKLY;BYDAY=MO"
        reminder.generated_through = None
        await session.commit()

    check("both future moments were dropped", cancelled, 2)

    survivor = await get_occurrence(sent_id)
    check_true("the one already sent is untouched", survivor is not None)
    check("and still says sent", survivor.status, "sent")

    for gone_id in (ahead_one, ahead_two):
        check_true("a replaced moment is gone", await find_occurrence(gone_id) is None)

    # And the new rule produces moments of its own.
    async with async_session_factory() as session:
        reminder = await session.get(Reminder, reminder_id)
    engine = ReminderEngine(channels=fake_channels(), now_fn=lambda: now)
    written = await engine.generate_for(reminder, now=now)
    check_true("the new rule generated something", written > 0)


# ----------------------------------------------------------------
# 15. Deleting a reminder
# ----------------------------------------------------------------


async def test_delete_keeps_history_and_stops_sending(fx: Fixture) -> None:
    print("\n15. Deleting cancels the future and keeps the record")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder()

    sent_id = await fx.make_occurrence(
        reminder_id,
        now - timedelta(days=1),
        status="sent",
        sent_at=now - timedelta(days=1),
    )
    ahead_id = await fx.make_occurrence(reminder_id, now + timedelta(days=1))
    due_now_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    # What DELETE does.
    async with async_session_factory() as session:
        ahead = await session.execute(
            select(Occurrence).where(
                Occurrence.reminder_id == reminder_id,
                Occurrence.due_at > now,
                Occurrence.status.in_(["scheduled", "claimed"]),
            )
        )
        for occurrence in ahead.scalars().all():
            occurrence.status = "cancelled"
            occurrence.outcome_reason = "The reminder was deleted."

        reminder = await session.get(Reminder, reminder_id)
        reminder.deleted_at = now
        await session.commit()

    survivor = await get_occurrence(sent_id)
    check("the sent one is still sent", survivor.status, "sent")
    check("the future one is cancelled", (await get_occurrence(ahead_id)).status, "cancelled")

    # The important half: the tick must not pick up a deleted reminder's row,
    # even one that is due right now and still says scheduled.
    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()
    check("a deleted reminder is never claimed", stats.claimed, 0)
    check("and nothing was sent", len(channels["email"].sent), 0)
    check(
        "its due row is left alone",
        (await get_occurrence(due_now_id)).status,
        "scheduled",
    )

    # And the nightly top-up must not refill it.
    async with async_session_factory() as session:
        reminder = await session.get(Reminder, reminder_id)
        reminder.generated_through = None
        await session.commit()
    before = await count_occurrences(reminder_id)
    await engine.top_up()
    check(
        "the top-up does not refill a deleted reminder",
        await count_occurrences(reminder_id),
        before,
    )


# ----------------------------------------------------------------
# 16. Pausing
# ----------------------------------------------------------------


async def test_pause_is_reversible(fx: Fixture) -> None:
    print("\n16. Pausing stops the queue without emptying it")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder(is_paused=True)
    occurrence_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    await engine.tick()
    check(
        "paused: the moment is still waiting",
        (await get_occurrence(occurrence_id)).status,
        "scheduled",
    )

    # Unpausing resumes rather than restarts: the same row goes out, because
    # pausing never deleted it. This is the difference from deleting, and the
    # reason the two are separate flags.
    async with async_session_factory() as session:
        reminder = await session.get(Reminder, reminder_id)
        reminder.is_paused = False
        await session.commit()

    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()
    check("unpaused: it is claimed", stats.claimed, 1)
    check(
        "and the very same moment is sent",
        (await get_occurrence(occurrence_id)).status,
        "sent",
    )


# ----------------------------------------------------------------
# Runner
# ----------------------------------------------------------------


# ----------------------------------------------------------------
# 17. Deleting a whole agent
# ----------------------------------------------------------------


async def test_deleting_an_agent_stops_it(fx: Fixture) -> None:
    print("\n17. Deleting an agent stops everything and keeps the record")

    now = utc(2026, 11, 10, 10, 0)
    reminder_id = await fx.make_reminder()

    done_id = await fx.make_occurrence(
        reminder_id, now - timedelta(days=2), status="done"
    )
    # Sent and waiting for an answer: without the cancel, escalation would
    # still climb to the next rung after the agent is gone.
    sent_id = await fx.make_occurrence(
        reminder_id,
        now - timedelta(minutes=30),
        status="sent",
        sent_at=now - timedelta(minutes=30),
        next_attempt_at=now - timedelta(minutes=1),
    )
    due_now_id = await fx.make_occurrence(reminder_id, now - timedelta(minutes=1))
    ahead_id = await fx.make_occurrence(reminder_id, now + timedelta(days=1))

    async with async_session_factory() as session:
        session.add(
            ChannelSetting(
                agent_id=fx.agent_id,
                channel="email",
                config={"host": "smtp.example.test"},
                secrets_encrypted="gAAAAA-pretend",
                is_enabled=True,
            )
        )
        await session.commit()

    async with async_session_factory() as session:
        agent = await session.get(Agent, fx.agent_id)
        old_slug = agent.slug
        result = await retire_agent(session, agent, now=now)
        await session.commit()

    check("three waiting rows were cancelled", result.cancelled, 3)
    check("the saved email details were erased", result.settings_erased, 1)
    check("the done one is still done", (await get_occurrence(done_id)).status, "done")
    for label, occ_id in (("sent", sent_id), ("due-now", due_now_id), ("future", ahead_id)):
        occ = await get_occurrence(occ_id)
        check(f"the {label} one is cancelled", occ.status, "cancelled")
        check(f"and says why ({label})", occ.outcome_reason, CANCEL_REASON)

    async with async_session_factory() as session:
        agent = await session.get(Agent, fx.agent_id)
        check("the agent is switched off", agent.is_active, False)
        check_true("the agent is marked deleted", agent.deleted_at is not None)
        check_true("its slug is freed for reuse", agent.slug != old_slug)
        check_true("and still says what it was", agent.slug.startswith(old_slug))
        remaining = await session.scalar(
            select(func.count()).select_from(ChannelSetting).where(
                ChannelSetting.agent_id == fx.agent_id
            )
        )
        check("no saved secrets remain", remaining, 0)
        reminder = await session.get(Reminder, reminder_id)
        check_true("the reminder row itself is kept", reminder is not None)

    channels = fake_channels()
    engine = ReminderEngine(channels=channels, now_fn=lambda: now)
    stats = await engine.tick()
    escalated = await engine.escalate()
    check("nothing is claimed afterwards", stats.claimed, 0)
    check_true("nothing is escalated afterwards", escalated.claimed == 0)
    check("and nothing was sent", len(channels["email"].sent), 0)

    async with async_session_factory() as session:
        reminder = await session.get(Reminder, reminder_id)
        reminder.generated_through = None
        await session.commit()
    before = await count_occurrences(reminder_id)
    await engine.top_up()
    check(
        "the nightly top-up does not refill it",
        await count_occurrences(reminder_id),
        before,
    )


async def run() -> int:
    print("=" * 68)
    print("Reminder engine - integration tests (needs postgres)")
    print("=" * 68)

    from app.database import close_database, verify_database_connection

    if not await verify_database_connection():
        print(
            "\nCannot reach the database.\n"
            "Start it with:  docker compose up -d postgres redis\n"
            "then:           python -m alembic upgrade head"
        )
        return 2

    stray = await stray_due_rows()
    if stray:
        print(
            f"\n{len(stray)} occurrence(s) in this database are already due at the\n"
            f"suite's latest fake clock ({LATEST_FAKE_CLOCK:%d %b %Y %H:%M} UTC). The\n"
            "ticks here would claim and send them alongside each test's own row,\n"
            "and the totals the checks read would come out too high — test_quiet_hours\n"
            "fails on 'the row was claimed' and 'nothing was sent'.\n"
            "\nUsually a run that was interrupted before its teardown. Clear them:\n"
            "  delete from occurrences where status = 'scheduled'\n"
            f"    and due_at <= '{LATEST_FAKE_CLOCK:%Y-%m-%d %H:%M}+00';\n"
        )
        for occurrence_id, due_at in stray:
            print(f"  {occurrence_id}  due {due_at:%Y-%m-%d %H:%M} UTC")
        return 2

    tests = [
        test_no_double_send,
        test_grace_window,
        test_quiet_hours,
        test_ladder_skips_unconfigured,
        test_escalation_climbs,
        test_send_failure_climbs_immediately,
        test_attempt_cap,
        test_top_up_is_idempotent,
        test_snooze_does_not_move_the_rule,
        test_mark_done_is_idempotent,
        test_opt_out_is_absolute,
        test_stale_claims_recovered,
        test_paused_reminders_are_not_claimed,
        test_editing_a_schedule_spares_history,
        test_delete_keeps_history_and_stops_sending,
        test_pause_is_reversible,
        test_deleting_an_agent_stops_it,
    ]

    for test in tests:
        # A fresh account per test, so one test's rows can never explain
        # another's result.
        fixture = Fixture()
        await fixture.setup()
        try:
            await test(fixture)
        except Exception as exc:
            import traceback

            print(f"  FAIL  {test.__name__} raised {type(exc).__name__}: {exc}")
            traceback.print_exc()
            _failures.append(test.__name__)
        finally:
            await fixture.teardown()

    await close_database()

    print("\n" + "=" * 68)
    if _failures:
        print(f"FAILED - {len(_failures)} of {_checks} checks failed:")
        for name in _failures:
            print(f"  - {name}")
        print("=" * 68)
        return 1

    print(f"All {_checks} checks passed.")
    print("=" * 68)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
