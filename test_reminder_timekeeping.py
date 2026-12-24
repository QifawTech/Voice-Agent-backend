"""
Unit tests for the reminder engine's time handling and occurrence generation.

No database, no Redis, no containers, no network. Everything here is pure
logic, which is exactly why it is worth having: the bugs these cover do not
show up in testing, they show up as a phone call at 2:30 in the morning.

Run:

    python test_reminder_timekeeping.py

Exits non-zero if any check fails, so it is safe to wire into CI.

What is covered, and why each one is here:

    timezone conversion      "21:00 her time" has to be 21:00 in July too
    DST - ambiguous hour     the hour that happens twice, in November
    DST - nonexistent hour   the hour the clock skips, in March
    rules across a DST edge  09:00 daily must stay 09:00 local, not 09:00 UTC
    quiet hours wrapping     22:00 to 07:00 is not start <= t < end
    expiry warnings          one passport date, four occurrences, four phrases
    nothing in the past      a new reminder must not fire for last month
    answer tokens            a "done" link cannot be edited into a "snooze"
"""

import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

# Dummy settings so app.config validates and app.database can build an engine.
# The engine is never connected to - create_async_engine is lazy.
import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:5432/none")
os.environ.setdefault("SECRET_KEY", "test-secret-for-token-signing")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key-not-used")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.models.reminder import Reminder  # noqa: E402
from app.services import occurrence_generator  # noqa: E402
from app.services.answer_tokens import (  # noqa: E402
    make_token,
    verify_token,
)
from app.services.message_builder import expiry_phrase  # noqa: E402
from app.services.occurrence_generator import (  # noqa: E402
    InvalidSchedule,
    normalise_warn_before_days,
    validate_rrule,
)
from app.services.timekeeping import (  # noqa: E402
    combine_local,
    is_within_quiet_hours,
    next_quiet_hours_end,
    to_local,
    to_utc,
)

IST = "Asia/Kolkata"
NY = "America/New_York"
LONDON = "Europe/London"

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


def check_raises(label: str, exc_type, fn, *args, **kwargs) -> None:
    global _checks
    _checks += 1
    try:
        fn(*args, **kwargs)
    except exc_type:
        print(f"  ok    {label}")
        return
    except Exception as exc:
        print(f"  FAIL  {label}\n          expected {exc_type.__name__}, got {type(exc).__name__}: {exc}")
        _failures.append(label)
        return
    print(f"  FAIL  {label}\n          expected {exc_type.__name__}, nothing raised")
    _failures.append(label)


def utc(y, mo, d, h=0, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


def make_reminder(**overrides) -> Reminder:
    """
    A Reminder that was never near a database.

    SQLAlchemy column defaults are applied on flush, not on construction, so
    every field the generator reads is set explicitly here. Forgetting one
    would give a None that looks like a generator bug.
    """
    fields = {
        "title": "Test reminder",
        "category": "bill",
        "schedule_kind": "repeating",
        "rrule": "FREQ=DAILY",
        "due_date": None,
        "warn_before_days": [],
        "time_of_day": time(9, 0),
        "timezone": IST,
        "channel_ladder": ["email"],
        "max_attempts": 3,
        "grace_minutes": 120,
        "is_paused": False,
    }
    fields.update(overrides)
    return Reminder(**fields)


# ----------------------------------------------------------------
# 1. Plain conversion
# ----------------------------------------------------------------


def test_basic_conversion() -> None:
    print("\n1. Timezone conversion")

    # India is UTC+5:30 all year - no DST, which is why none of the hard cases
    # below bite today, and why they have to be tested anyway.
    check(
        "21:00 in Chennai is 15:30 UTC",
        to_utc(datetime(2026, 11, 10, 21, 0), IST),
        utc(2026, 11, 10, 15, 30),
    )
    check(
        "and back again",
        to_local(utc(2026, 11, 10, 15, 30), IST),
        datetime(2026, 11, 10, 21, 0),
    )
    # Across the date line: 23:30 UTC is already tomorrow in Chennai.
    check(
        "05:00 local on the 11th is 23:30 UTC on the 10th",
        to_utc(datetime(2026, 11, 11, 5, 0), IST),
        utc(2026, 11, 10, 23, 30),
    )
    check_raises(
        "an aware datetime is rejected, not silently reinterpreted",
        ValueError,
        to_utc,
        utc(2026, 11, 10, 21, 0),
        IST,
    )
    # An unknown zone falls back rather than taking the tick loop down with it.
    check_true(
        "an unknown timezone falls back instead of raising",
        to_utc(datetime(2026, 11, 10, 21, 0), "Mars/Olympus_Mons") is not None,
    )


# ----------------------------------------------------------------
# 2. The hour that happens twice
# ----------------------------------------------------------------


def test_ambiguous_hour() -> None:
    print("\n2. DST: the ambiguous hour (clocks go back)")

    # 1 November 2026 is the first Sunday in November: at 02:00 EDT New York
    # clocks go back to 01:00 EST, so 01:30 happens twice -
    # once at 05:30 UTC (EDT, -4) and again at 06:30 UTC (EST, -5).
    #
    # The engine picks the earlier one. A reminder that goes out an hour early
    # once a year is a smaller failure than one that goes out an hour late,
    # and for medicine that difference is the whole argument.
    first = utc(2026, 11, 1, 5, 30)
    second = utc(2026, 11, 1, 6, 30)

    both_are_0130 = (
        to_local(first, NY) == datetime(2026, 11, 1, 1, 30)
        and to_local(second, NY) == datetime(2026, 11, 1, 1, 30)
    )
    check_true("01:30 really does occur twice that day", both_are_0130)
    check(
        "the earlier of the two is chosen",
        to_utc(datetime(2026, 11, 1, 1, 30), NY),
        first,
    )


# ----------------------------------------------------------------
# 3. The hour that does not exist
# ----------------------------------------------------------------


def test_nonexistent_hour() -> None:
    print("\n3. DST: the nonexistent hour (clocks go forward)")

    # 8 March 2026 is the second Sunday in March: at 02:00 EST New York clocks
    # jump to 03:00 EDT, so no clock in New York shows 02:30 that day.
    #
    # A naive conversion still returns *something* - an instant an hour away
    # from what was asked for, with no indication anything happened. The engine
    # moves forward to the first instant that does exist instead.
    asked = datetime(2026, 3, 8, 2, 30)
    result = to_utc(asked, NY)

    check("02:30 moves forward to 03:00 EDT, which is 07:00 UTC", result, utc(2026, 3, 8, 7, 0))
    check(
        "and the local time it reports is the one it will really fire at",
        to_local(result, NY),
        datetime(2026, 3, 8, 3, 0),
    )

    # combine_local returns the corrected local time, not the asked-for one.
    # Storing 02:30 would make the dashboard disagree with reality on exactly
    # the day that is hardest to debug.
    _, corrected = combine_local(date(2026, 3, 8), time(2, 30), NY)
    check("combine_local reports the corrected wall time", corrected, datetime(2026, 3, 8, 3, 0))

    # An ordinary day is untouched by any of that machinery.
    check(
        "an ordinary day converts normally",
        to_utc(datetime(2026, 3, 15, 2, 30), NY),
        utc(2026, 3, 15, 6, 30),
    )


# ----------------------------------------------------------------
# 4. A repeat rule crossing a DST boundary
# ----------------------------------------------------------------


def test_rule_across_dst() -> None:
    print("\n4. A daily rule across a DST boundary")

    # The test that proves rules are expanded in local time rather than UTC.
    # London moves to BST on 29 March 2026. A reminder set for 09:00 must stay
    # at 09:00 on someone's kitchen clock - which means the UTC instant it
    # fires at has to shift by an hour, from 09:00 to 08:00.
    #
    # Expanding the rule in UTC would keep the UTC hour fixed and move the
    # local time to 10:00, and the person would be reminded an hour late for
    # the next six months.
    reminder = make_reminder(rrule="FREQ=DAILY", time_of_day=time(9, 0), timezone=LONDON)
    now = utc(2026, 3, 27, 0, 0)

    specs = occurrence_generator.generate(reminder, horizon_days=5, now=now)
    by_date = {s.local_due_at.date(): s for s in specs}

    check("every day is generated", len(specs), 5)
    check_true(
        "every one is at 09:00 on the wall clock",
        all(s.local_due_at.time() == time(9, 0) for s in specs),
    )
    check(
        "before the change, 09:00 local is 09:00 UTC (GMT)",
        by_date[date(2026, 3, 28)].due_at,
        utc(2026, 3, 28, 9, 0),
    )
    check(
        "after the change, 09:00 local is 08:00 UTC (BST)",
        by_date[date(2026, 3, 30)].due_at,
        utc(2026, 3, 30, 8, 0),
    )


# ----------------------------------------------------------------
# 5. Quiet hours
# ----------------------------------------------------------------


def test_quiet_hours() -> None:
    print("\n5. Quiet hours")

    start, end = time(22, 0), time(7, 0)

    # The window wraps midnight, so a naive `start <= t < end` is not merely
    # wrong - it is inverted, and would call people only between 22:00 and
    # 07:00 while refusing to call them during the day.
    check_true("23:00 is inside 22:00-07:00", is_within_quiet_hours(time(23, 0), start, end))
    check_true("02:00 is inside", is_within_quiet_hours(time(2, 0), start, end))
    check_true("06:59 is inside", is_within_quiet_hours(time(6, 59), start, end))
    check("07:00 is outside - the window ends there", is_within_quiet_hours(time(7, 0), start, end), False)
    check("09:00 is outside", is_within_quiet_hours(time(9, 0), start, end), False)
    check("21:59 is outside", is_within_quiet_hours(time(21, 59), start, end), False)
    check_true("22:00 is inside - the window starts there", is_within_quiet_hours(time(22, 0), start, end))

    # A window inside one day still has to work.
    check_true("03:00 is inside 01:00-06:00", is_within_quiet_hours(time(3, 0), time(1, 0), time(6, 0)))
    check("08:00 is outside 01:00-06:00", is_within_quiet_hours(time(8, 0), time(1, 0), time(6, 0)), False)

    # Equal start and end means no quiet hours - not a 24-hour window that
    # would silently block every reminder a person ever sets.
    check(
        "start == end means no quiet hours at all",
        is_within_quiet_hours(time(14, 0), time(9, 0), time(9, 0)),
        False,
    )

    print("\n   Where quiet hours push a reminder to")
    _, local = next_quiet_hours_end(datetime(2026, 11, 10, 23, 30), start, end, IST)
    check("23:30 waits for 07:00 the next morning", local, datetime(2026, 11, 11, 7, 0))

    _, local = next_quiet_hours_end(datetime(2026, 11, 10, 3, 0), start, end, IST)
    check("03:00 waits only until 07:00 the same day", local, datetime(2026, 11, 10, 7, 0))

    _, local = next_quiet_hours_end(datetime(2026, 11, 10, 9, 0), start, end, IST)
    check("09:00 is not moved at all", local, datetime(2026, 11, 10, 9, 0))


# ----------------------------------------------------------------
# 6. Repeating rules
# ----------------------------------------------------------------


def test_repeating_rules() -> None:
    print("\n6. Repeating rules")

    reminder = make_reminder(
        rrule="FREQ=MONTHLY;BYMONTHDAY=5", time_of_day=time(9, 0), timezone=IST
    )
    now = utc(2026, 11, 10, 0, 0)
    specs = occurrence_generator.generate(reminder, horizon_days=90, now=now)

    check("three 5ths in the next 90 days", len(specs), 3)
    check(
        "they are the 5ths of the following months",
        [s.local_due_at.date() for s in specs],
        [date(2026, 12, 5), date(2027, 1, 5), date(2027, 2, 5)],
    )
    check_true("each at 09:00 local", all(s.local_due_at.time() == time(9, 0) for s in specs))
    check(
        "09:00 IST is 03:30 UTC",
        specs[0].due_at,
        utc(2026, 12, 5, 3, 30),
    )
    check_true(
        "a repeating occurrence carries no expiry offset",
        all(s.offset_days is None for s in specs),
    )

    print("\n   Nothing is generated in the past")
    # A reminder created on the 10th for "the 5th of every month" must not
    # immediately fire for the 5th that has already gone.
    check_true(
        "every generated moment is in the future",
        all(s.due_at > now for s in specs),
    )

    # Set up at 20:55 for 21:00 the same evening: tonight must be included, or
    # the person waits a day to see their first reminder.
    tonight = make_reminder(rrule="FREQ=DAILY", time_of_day=time(21, 0), timezone=IST)
    specs = occurrence_generator.generate(
        tonight, horizon_days=2, now=utc(2026, 11, 10, 15, 25)  # 20:55 IST
    )
    check("a reminder set five minutes early still fires tonight",
          specs[0].local_due_at, datetime(2026, 11, 10, 21, 0))

    print("\n   Bad rules are rejected at the edge")
    check_raises("an empty rule is rejected", InvalidSchedule, validate_rrule, "")
    check_raises("nonsense is rejected", InvalidSchedule, validate_rrule, "EVERY TUESDAY-ISH")
    # DTSTART inside the rule would silently override the time the person
    # picked, so it is refused rather than honoured.
    check_raises(
        "a rule carrying its own DTSTART is rejected",
        InvalidSchedule,
        validate_rrule,
        "DTSTART:20260101T090000\nFREQ=DAILY",
    )
    check("a good rule comes back unchanged", validate_rrule("FREQ=WEEKLY;BYDAY=MO"), "FREQ=WEEKLY;BYDAY=MO")


# ----------------------------------------------------------------
# 7. Expiry reminders
# ----------------------------------------------------------------


def test_expiry_reminders() -> None:
    print("\n7. Expiry reminders - one date, several warnings")

    # The plan's passport case. A reminder on the expiry day is useless: most
    # countries refuse entry with under six months of validity, so the warning
    # that matters is the one nine months out.
    reminder = make_reminder(
        schedule_kind="expiry",
        rrule=None,
        due_date=date(2027, 3, 12),
        warn_before_days=[270, 90, 30, 0],
        time_of_day=time(9, 0),
        timezone=IST,
    )
    now = utc(2026, 5, 1, 0, 0)
    specs = occurrence_generator.generate(reminder, horizon_days=400, now=now)

    check("one occurrence per warning", len(specs), 4)
    check(
        "the dates count back from the expiry",
        [s.local_due_at.date() for s in specs],
        [date(2026, 6, 15), date(2026, 12, 12), date(2027, 2, 10), date(2027, 3, 12)],
    )
    check(
        "each knows how far out it is",
        [s.offset_days for s in specs],
        [270, 90, 30, 0],
    )

    print("\n   Warnings already behind us are skipped, not fired late")
    # Set up on 1 January 2027, ten weeks before the passport expires. By then
    # the nine-month warning (15 Jun 2026) and the three-month one
    # (12 Dec 2026) have both gone, and firing them now would be worse than
    # useless - it would say "nine months left" about a date ten weeks away.
    specs = occurrence_generator.generate(
        reminder, horizon_days=400, now=utc(2027, 1, 1, 0, 0)
    )
    check("only the warnings still ahead are generated", len(specs), 2)
    check("which are the 30-day and the day itself", [s.offset_days for s in specs], [30, 0])

    # And the boundary that caught this test out when it was first written:
    # on 10 November 2026 the 12 December warning is still ahead, so three
    # warnings remain, not two.
    specs = occurrence_generator.generate(
        reminder, horizon_days=400, now=utc(2026, 11, 10, 0, 0)
    )
    check(
        "a warning later this year still counts as ahead",
        [s.offset_days for s in specs],
        [90, 30, 0],
    )

    print("\n   The warning ladder is cleaned up")
    check("duplicates are removed and the order is furthest-first",
          normalise_warn_before_days([30, 90, 30, 0, 90]), [90, 30, 0])
    check("an empty ladder becomes the default", normalise_warn_before_days([]), [270, 90, 30, 0])
    check("so does None", normalise_warn_before_days(None), [270, 90, 30, 0])
    check_raises("a negative warning is rejected", InvalidSchedule, normalise_warn_before_days, [-5])
    check_raises("a non-number is rejected", InvalidSchedule, normalise_warn_before_days, ["soon"])

    print("\n   An expiry with no date is a setup error, not an empty schedule")
    check_raises(
        "generating without a due date raises",
        InvalidSchedule,
        occurrence_generator.generate,
        make_reminder(schedule_kind="expiry", rrule=None, due_date=None),
    )


# ----------------------------------------------------------------
# 8. Wording
# ----------------------------------------------------------------


def test_wording() -> None:
    print("\n8. How far off an expiry is, in words")

    # "expires in 270 days" is correct and useless. Nine months is the unit
    # someone uses when deciding whether to start a passport renewal.
    check("today", expiry_phrase(0), "expires today")
    check("tomorrow", expiry_phrase(1), "expires tomorrow")
    check("30 days", expiry_phrase(30), "expires in 30 days")
    check("90 days reads as months", expiry_phrase(90), "expires in about 3 months")
    check("270 days reads as nine months", expiry_phrase(270), "expires in about 9 months")
    check("365 days reads as a year", expiry_phrase(365), "expires in about a year")
    check("a repeating reminder has no such phrase", expiry_phrase(None), None)

    print("\n   Rules in plain words")
    check(
        "monthly on the 5th",
        occurrence_generator.describe(
            make_reminder(rrule="FREQ=MONTHLY;BYMONTHDAY=5", time_of_day=time(9, 0))
        ),
        "Every month on the 5th at 09:00",
    )
    check(
        "the ordinal is right for 1, not '1th'",
        occurrence_generator.describe(
            make_reminder(rrule="FREQ=MONTHLY;BYMONTHDAY=1", time_of_day=time(9, 0))
        ),
        "Every month on the 1st at 09:00",
    )
    check(
        "daily",
        occurrence_generator.describe(
            make_reminder(rrule="FREQ=DAILY", time_of_day=time(21, 0))
        ),
        "Every day at 21:00",
    )
    check(
        "an expiry reports its warning count",
        occurrence_generator.describe(
            make_reminder(
                schedule_kind="expiry",
                rrule=None,
                due_date=date(2027, 3, 12),
                warn_before_days=[270, 90, 30, 0],
            )
        ),
        "Expires 12 Mar 2027 · 4 warnings",
    )


# ----------------------------------------------------------------
# 9. Answer tokens
# ----------------------------------------------------------------


def test_answer_tokens() -> None:
    print("\n9. Answer tokens - the authority in an emailed link")

    occurrence_id = "11111111-2222-3333-4444-555555555555"
    other_id = "99999999-2222-3333-4444-555555555555"

    done = make_token(occurrence_id, "done")
    snooze = make_token(occurrence_id, "snooze")

    check_true("a token verifies for its own occurrence and action",
               verify_token(occurrence_id, "done", done))
    check_true("and is stable across calls", make_token(occurrence_id, "done") == done)

    # The action is inside the signature, so a link cannot be edited from one
    # action into another by changing the path.
    check("a done token does not work as a snooze token",
          verify_token(occurrence_id, "snooze", done), False)
    check("a snooze token does not work as a done token",
          verify_token(occurrence_id, "done", snooze), False)

    # Without the secret, no token can be produced - so nobody can close
    # someone else's reminders by walking through ids.
    check("a token for one occurrence does not work for another",
          verify_token(other_id, "done", done), False)
    check("a tampered token is rejected", verify_token(occurrence_id, "done", done[:-2] + "xy"), False)
    check("an empty token is rejected", verify_token(occurrence_id, "done", ""), False)
    check("an unknown action is rejected", verify_token(occurrence_id, "explode", done), False)


def main() -> int:
    print("=" * 68)
    print("Reminder engine - time handling and occurrence generation")
    print("=" * 68)

    test_basic_conversion()
    test_ambiguous_hour()
    test_nonexistent_hour()
    test_rule_across_dst()
    test_quiet_hours()
    test_repeating_rules()
    test_expiry_reminders()
    test_wording()
    test_answer_tokens()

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
    sys.exit(main())
