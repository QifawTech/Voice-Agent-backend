"""
Voice Agent Platform — Occurrence Generation

Turns a rule into dated rows. This is the half of the engine that decides
*when*; the engine decides *whether* and *how*.

Three shapes generate:

    once        one date and time (an appointment, a flight, a custom note)
    repeating   an RRULE expanded in the reminder's own timezone
    expiry      one due date fanned out into several warnings before it

Every shape can also have advance warnings and bounded follow-ups after the
date. Each moment records its stage (advance, due, overdue) and the date it is
about, so finishing one month's bill closes only that month's moments.

The third shape in the plan, `balance` ("FASTag running low"), needs an API
call per provider and generates nothing yet.

Expansion happens in LOCAL wall-clock time and only then converts to UTC. The
reverse — expanding in UTC and converting for display — looks equivalent and
is not: "the 5th of every month at 09:00" has to stay 09:00 across a DST
boundary, and only a local expansion does that.

Nothing in the past is ever generated. A row due before now would either fire
immediately or be marked missed on arrival, and neither is what someone means
when they set up a reminder.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from dateutil.rrule import rrulestr

from app.logger import get_logger
from app.models.reminder import DEFAULT_WARN_BEFORE_DAYS, Reminder
from app.services.reminder_intents import MAX_FOLLOW_UP_DAYS, MAX_FOLLOW_UPS
from app.services.timekeeping import combine_local, to_local, utcnow

logger = get_logger(__name__)

# An RRULE is expanded by a library that will happily accept a rule producing
# millions of dates. This caps one expansion, so a malformed FREQ=SECONDLY
# cannot exhaust memory for every other account.
MAX_OCCURRENCES_PER_RUN = 500


class InvalidSchedule(ValueError):
    """A rule that cannot produce occurrences. Raised at the API edge."""


@dataclass(frozen=True)
class OccurrenceSpec:
    """One moment to be written, before it is a database row."""

    due_at: datetime        # UTC, aware
    local_due_at: datetime  # wall clock, naive
    offset_days: int | None # days before the date (negative = after it)
    stage: str | None = None          # advance | due | overdue
    anchor_date: date | None = None   # the date this moment is about


def validate_rrule(rule: str) -> str:
    """
    Check an RRULE string before it is stored.

    DTSTART is rejected rather than honoured: the engine supplies it from the
    reminder's timezone and time_of_day, and a DTSTART inside the string would
    silently override the time the person chose.
    """
    text = (rule or "").strip()
    if not text:
        raise InvalidSchedule("A repeating reminder needs a repeat rule.")
    if "DTSTART" in text.upper():
        raise InvalidSchedule(
            "Leave DTSTART out of the rule — the reminder's own date and time "
            "are used instead."
        )
    try:
        rrulestr(text, dtstart=datetime(2026, 1, 1, 9, 0))
    except Exception as exc:
        raise InvalidSchedule(f"Could not read that repeat rule: {exc}") from exc
    return text


def normalise_warn_before_days(values: list | None) -> list[int]:
    """
    Clean a warning ladder: whole days, no duplicates, furthest-out first.

    An empty list becomes the default ladder rather than staying empty. An
    expiry reminder with no warnings is a reminder that only tells you on the
    day it is already too late — the exact failure the plan calls out for
    passports.
    """
    if not values:
        return list(DEFAULT_WARN_BEFORE_DAYS)

    cleaned: set[int] = set()
    for v in values:
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise InvalidSchedule(f"'{v}' is not a number of days.")
        if n < 0:
            raise InvalidSchedule(
                "A warning cannot be a negative number of days before the date."
            )
        if n > 3650:
            raise InvalidSchedule("Warnings more than ten years ahead are not useful.")
        cleaned.add(n)

    return sorted(cleaned, reverse=True)


def generate(
    reminder: Reminder,
    *,
    horizon_days: int = 60,
    now: datetime | None = None,
) -> list[OccurrenceSpec]:
    """
    Every moment this rule is due between now and `horizon_days` ahead.

    Safe to call repeatedly: it returns specs, and the unique index on
    (reminder_id, due_at) is what makes writing them idempotent. That is why
    the nightly top-up can re-run without a cursor and without duplicating.
    """
    now = now or utcnow()
    window_end = now + timedelta(days=horizon_days)

    if reminder.schedule_kind == "balance":
        # Needs a per-provider API call to know whether anything is due.
        return []
    if reminder.schedule_kind not in ("once", "repeating", "expiry"):
        raise InvalidSchedule(f"Unknown schedule kind '{reminder.schedule_kind}'.")

    return _generate_moments(reminder, now, window_end)


def normalise_advance_days(values: list | None) -> list[int]:
    """
    Advance warnings for a one-time or repeating reminder: "2 days before".

    Unlike an expiry, empty stays empty. A bill on the 5th with no warnings
    is reminded on the 5th, which is what the person asked for; the expiry
    default (nine months, three, one) would be absurd for a gas bill.
    """
    if not values:
        return []
    return [d for d in normalise_warn_before_days(values) if d > 0]


def normalise_follow_up_days(values: list | None) -> list[int]:
    """
    Bounded follow-ups after the date: whole days, 1 to 90, at most five.

    "It never chases forever" applies after the date as much as before it.
    """
    if not values:
        return []
    cleaned: set[int] = set()
    for v in values:
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise InvalidSchedule(f"'{v}' is not a number of days.")
        if n < 1 or n > MAX_FOLLOW_UP_DAYS:
            raise InvalidSchedule(
                f"A follow-up must be between 1 and {MAX_FOLLOW_UP_DAYS} days "
                "after the date."
            )
        cleaned.add(n)
    if len(cleaned) > MAX_FOLLOW_UPS:
        raise InvalidSchedule(f"At most {MAX_FOLLOW_UPS} follow-ups.")
    return sorted(cleaned)


def shortest_repeat_gap_days(rule_text: str) -> float:
    """
    The shortest gap between two repeats of a rule, in days.

    Used to refuse settings that would collide: a warning "2 days before" on a
    daily reminder lands on the previous day's reminder, and a follow-up a week
    after a weekly one lands on next week's. Measured over two years so a rule
    like "the 31st of each month" (gaps of 30 and 31, and none in February) is
    judged on its real shortest gap.
    """
    rule = rrulestr(rule_text, dtstart=datetime(2026, 1, 1, 9, 0))
    dates = []
    for when in rule:
        dates.append(when)
        if len(dates) >= 120 or when.year > 2027:
            break
    if len(dates) < 2:
        return float("inf")
    return min(
        (b - a).total_seconds() / 86400 for a, b in zip(dates, dates[1:])
    )


def _stage_for(offset: int) -> str:
    if offset > 0:
        return "advance"
    if offset == 0:
        return "due"
    return "overdue"


# When two moments of one rule land on the same minute, which one is kept.
# The unique index allows only one; the due-day reminder is the one that
# matters most, and a warning is more useful than a follow-up.
_STAGE_PRIORITY = {"due": 0, "advance": 1, "overdue": 2}


def _anchors(
    reminder: Reminder, now: datetime, window_end: datetime, reach_back: int, reach_ahead: int
) -> list[tuple[date, time]]:
    """
    The dates (and event times) this reminder is about, around the window.

    once        the one date
    expiry      the one date
    repeating   every date of the rule, expanded in the reminder's own
                timezone, widened by the furthest warning ahead and the
                furthest follow-up behind, so a warning for a date just past
                the window, or a follow-up for one just before it, is not lost
    """
    if reminder.schedule_kind in ("once", "expiry"):
        if reminder.due_date is None:
            if reminder.schedule_kind == "expiry":
                raise InvalidSchedule("An expiry reminder needs a date it expires on.")
            raise InvalidSchedule("A one-time reminder needs a date.")
        return [(reminder.due_date, reminder.time_of_day)]

    rule_text = validate_rrule(reminder.rrule)
    tz = reminder.timezone

    # The window, as wall-clock time in the reminder's own timezone. The rule
    # is expanded against these, so "the 5th" means the 5th where the person
    # lives, not the 5th in UTC.
    local_start = to_local(now, tz) - timedelta(days=reach_back)
    local_end = to_local(window_end, tz) + timedelta(days=reach_ahead)

    # DTSTART anchors the clock time. It is placed a little before the window
    # so a rule whose first date is today is not missed, while staying close
    # enough that dateutil is not walking years of history to reach the window.
    dtstart = datetime.combine(
        (local_start - timedelta(days=1)).date(), reminder.time_of_day
    )
    try:
        rule = rrulestr(rule_text, dtstart=dtstart)
    except Exception as exc:
        raise InvalidSchedule(f"Could not read that repeat rule: {exc}") from exc

    anchors: list[tuple[date, time]] = []
    for local_naive in rule.between(local_start, local_end, inc=True):
        # The rule can carry its own hour (FREQ=HOURLY, or a BYHOUR clause for
        # "8am and 8pm"). When it does not, dtstart's time comes back, which
        # is time_of_day, as intended.
        anchors.append((local_naive.date(), local_naive.time()))
        if len(anchors) >= MAX_OCCURRENCES_PER_RUN:
            logger.warning(
                "occurrence_generation_capped",
                reminder_id=str(reminder.id),
                cap=MAX_OCCURRENCES_PER_RUN,
                rrule=rule_text,
            )
            break
    return anchors


def _generate_moments(
    reminder: Reminder, now: datetime, window_end: datetime
) -> list[OccurrenceSpec]:
    """
    Every moment of one rule inside the window: advance warnings, the
    due-day reminder, and bounded follow-ups, each knowing the date it is
    about.

        Passport expires 12 March 2027 (expiry, warnings 270/90/30/0)
          15 Jun 2026   advance   270 days before
          12 Dec 2026   advance   90 days before
          10 Feb 2027   advance   30 days before
          12 Mar 2027   due

        Electricity bill, 5th monthly, 2 days ahead, follow-ups 3 and 7
          3 Dec  advance  · 5 Dec  due  · 8 Dec  overdue  · 12 Dec  overdue
          (all anchored to 5 Dec; "paid" on any of them closes all four)

    Moments already behind us are skipped, not fired late. Setting up a
    passport reminder four months before expiry does not immediately send the
    nine-month warning.
    """
    tz = reminder.timezone
    kind = reminder.schedule_kind

    if kind == "expiry":
        # The expiry ladder as it always was: the list itself says whether the
        # day itself is included.
        offsets = list(normalise_warn_before_days(reminder.warn_before_days))
    else:
        offsets = normalise_advance_days(reminder.warn_before_days) + [0]
    follow_ups = normalise_follow_up_days(getattr(reminder, "follow_up_days", None))
    offsets += [-d for d in follow_ups]

    lead = timedelta(minutes=int(getattr(reminder, "lead_minutes", 0) or 0))
    reach_ahead = max([o for o in offsets if o > 0], default=0) + 1
    reach_back = max(follow_ups, default=0) + 1

    chosen: dict[datetime, OccurrenceSpec] = {}
    for anchor_day, event_time in _anchors(reminder, now, window_end, reach_back, reach_ahead):
        for offset in offsets:
            send_local = datetime.combine(anchor_day - timedelta(days=offset), event_time) - lead
            due_at, local_due_at = combine_local(send_local.date(), send_local.time(), tz)
            if due_at <= now or due_at > window_end:
                continue
            stage = _stage_for(offset)
            spec = OccurrenceSpec(
                due_at=due_at,
                local_due_at=local_due_at,
                # Kept exactly as before for the two shapes that existed: an
                # expiry stores its offset (0 on the day), a repeating
                # reminder stores none on its own day. Other code reads
                # "offset_days is None" as "not an expiry warning".
                offset_days=None if (stage == "due" and kind != "expiry") else offset,
                stage=stage,
                anchor_date=anchor_day,
            )
            existing = chosen.get(due_at)
            if existing is None or _STAGE_PRIORITY[stage] < _STAGE_PRIORITY[existing.stage]:
                chosen[due_at] = spec

    specs = sorted(chosen.values(), key=lambda s: s.due_at)
    if len(specs) > MAX_OCCURRENCES_PER_RUN:
        specs = specs[:MAX_OCCURRENCES_PER_RUN]
    return specs


def describe(reminder: Reminder) -> str:
    """
    The rule in plain words, for logs and for the agenda screen.

    Deliberately small: it covers the rules the product actually offers and
    falls back to the raw rule rather than guessing at an RRULE nobody built a
    control for.
    """
    base = _describe_base(reminder)
    extras = []
    if reminder.schedule_kind != "expiry":
        ahead = normalise_advance_days(reminder.warn_before_days)
        if ahead:
            extras.append("warned " + ", ".join(f"{d}d" for d in ahead) + " ahead")
    follow = normalise_follow_up_days(getattr(reminder, "follow_up_days", None))
    if follow:
        extras.append(f"{len(follow)} follow-up{'s' if len(follow) != 1 else ''} after")
    lead = int(getattr(reminder, "lead_minutes", 0) or 0)
    if lead:
        extras.append(f"sent {lead} min before")
    return " · ".join([base] + extras)


def _describe_base(reminder: Reminder) -> str:
    at = reminder.time_of_day.strftime("%H:%M")

    if reminder.schedule_kind == "once":
        if reminder.due_date is None:
            return "No date set"
        d = reminder.due_date
        return f"Once on {d.day} {d.strftime('%b %Y')} at {at}"

    if reminder.schedule_kind == "expiry":
        if reminder.due_date is None:
            return "No date set"
        warnings = normalise_warn_before_days(reminder.warn_before_days)
        # Built by hand rather than with strftime("%-d"): the no-pad directive
        # is platform-specific and is not supported on Windows, where this also
        # has to run.
        d = reminder.due_date
        when = f"{d.day} {d.strftime('%b %Y')}"
        return f"Expires {when} · {len(warnings)} warnings"

    if reminder.schedule_kind == "balance":
        return f"Balance check at {at}"

    rule = (reminder.rrule or "").upper()
    parts = dict(p.split("=", 1) for p in rule.split(";") if "=" in p)
    freq = parts.get("FREQ")
    # A preset may fire several times a day ("08:00 and 20:00"); the times in
    # the rule then win over time_of_day, which the generator ignores too.
    at = _times(parts) or at
    try:
        every = max(int(parts.get("INTERVAL", "1")), 1)
    except ValueError:
        every = 1
    unit = {"DAILY": "day", "WEEKLY": "week", "MONTHLY": "month", "YEARLY": "year"}.get(freq or "")
    if unit is None:
        return reminder.rrule or "No schedule"
    lead = f"Every {unit}" if every == 1 else f"Every {every} {unit}s"

    if freq == "WEEKLY" and parts.get("BYDAY"):
        days = parts["BYDAY"].split(",")
        if every == 1 and sorted(days) == sorted(["MO", "TU", "WE", "TH", "FR"]):
            return f"Every weekday at {at}"
        names = ", ".join(_WEEKDAY.get(d, d) for d in days)
        return f"{lead} on {names} at {at}"
    if freq == "MONTHLY" and parts.get("BYMONTHDAY"):
        return f"{lead} on the {_ordinal(parts['BYMONTHDAY'])} at {at}"
    if freq == "YEARLY" and parts.get("BYMONTH"):
        months = ", ".join(_MONTH.get(m, m) for m in parts["BYMONTH"].split(","))
        day = f" on the {_ordinal(parts['BYMONTHDAY'])}" if parts.get("BYMONTHDAY") else ""
        return f"Every year in {months}{day} at {at}"
    return f"{lead} at {at}"


_WEEKDAY = {"MO": "Mon", "TU": "Tue", "WE": "Wed", "TH": "Thu", "FR": "Fri", "SA": "Sat", "SU": "Sun"}
_MONTH = {str(i): m for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}


def _times(parts: dict[str, str]) -> str | None:
    """'08:00 and 20:00' from BYHOUR/BYMINUTE, or None when the rule has none."""
    if not parts.get("BYHOUR"):
        return None
    try:
        hours = [int(h) for h in parts["BYHOUR"].split(",")]
        minutes = [int(m) for m in parts.get("BYMINUTE", "0").split(",")]
    except ValueError:
        return None
    times = [f"{h:02d}:{m:02d}" for h in hours for m in minutes]
    return times[0] if len(times) == 1 else ", ".join(times[:-1]) + " and " + times[-1]


def _ordinal(day: str) -> str:
    try:
        n = int(day)
    except ValueError:
        return day
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"
