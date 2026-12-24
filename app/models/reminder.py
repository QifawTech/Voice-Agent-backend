"""
Voice Agent Platform — Reminder Model (the rule)

A reminder is the *recipe*, not the meal. "Electricity bill, 5th of every
month, 09:00" is written once and rarely changes; "5 November, 09:00" is one
actual moment with its own state, and lives in `occurrences`.

Conflating the two is the classic mistake in reminder systems, and the symptom
is always the same: snoozing tonight's reminder silently moves next month's.
Two tables, always.

Three shapes of reminder, not one — all three are needed or documents do not
work:

    repeating   electricity bill, 5th of every month   -> an RRULE
    expiry      passport expires 12 March 2027         -> due_date + warnings
    balance     FASTag running low                      -> a periodic check

Only `repeating` and `expiry` generate occurrences in this phase. `balance`
needs an API call per provider, so it is stored but not generated — the column
exists so adding it later is not a migration of live data.

Why warn_before_days must exist now: a passport reminder on the expiry day is
useless, because most countries refuse entry with under six months of validity.
One expiry date generates several occurrences, each knowing how far ahead it
is. Adding that later means rewriting occurrence generation.
"""

import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
)
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# once        one date and time: an appointment, a flight, a custom reminder
# repeating   an RRULE: medicine every night, a bill on the 5th
# expiry      one date with warnings before it: passport, insurance
# balance     stored, never generated: needs a live data source we do not have
SCHEDULE_KINDS = ("once", "repeating", "expiry", "balance")

# The original six. Still valid, but category is now open text: see
# SUGGESTED_CATEGORIES in app/services/reminder_intents.py.
CATEGORIES = ("bill", "medicine", "renewal", "document", "business", "personal")

# The default escalation ladder. Per reminder, because urgency differs:
# medicine is call-then-whatsapp, a Netflix renewal is email and nothing more.
DEFAULT_CHANNEL_LADDER = ["call", "whatsapp", "email"]

# Warning schedule for an expiry with none given: nine months, three months,
# one month, and the day itself. The nine-month rung is the one that matters
# for passports and the one every other product misses.
DEFAULT_WARN_BEFORE_DAYS = [270, 90, 30, 0]


class Reminder(Base):
    """The rule. One row, written once; occurrences are generated from it."""

    __tablename__ = "reminders"

    # ---- Primary Key ----
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    # ---- Associations ----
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

    # ---- What it is ----
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(
        String(30), nullable=False, default="personal"
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ---- What it is for (universal reminders) ----
    #
    # The intent: pay, renew, attend, depart, celebrate... It decides the
    # wording, whether to follow up after the date, and whether to wait for a
    # reply. See app/services/reminder_intents.py. Null on reminders made
    # before it existed; those are read through their category, unchanged.
    intent: Mapped[str | None] = mapped_column(String(30), nullable=True)

    # Optional details. Each is used only when given, and never sent empty:
    # WhatsApp rejects a template with a blank parameter, and "Amount: " with
    # nothing after it is worse than no amount.
    amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    # Why this reminder matters, in the user's words: "allow time for the
    # renewal process". Shown to the person.
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What to do, in the user's words, passed through unchanged. For medicine
    # this is the prescription as written ("1 tablet after food"); the platform
    # never rewrites, shortens or invents a dose.
    instructions: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ---- When ----
    schedule_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="repeating"
    )

    # RFC 5545 RRULE, without the DTSTART line: "FREQ=MONTHLY;BYMONTHDAY=5".
    # Expanded by dateutil. Used when schedule_kind = 'repeating'.
    rrule: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # Used when schedule_kind = 'expiry'.
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    warn_before_days: Mapped[list | None] = mapped_column(
        JSON, nullable=True, default=list
    )  # [270, 90, 30, 0] — days before due_date

    # The wall-clock time, in the reminder's own timezone. Stored apart from the
    # rule so "monthly on the 5th" and "at 09:00" stay independently editable.
    time_of_day: Mapped[time] = mapped_column(
        Time, nullable=False, default=time(9, 0)
    )

    # Send this many minutes before time_of_day. For events with a clock time
    # of their own: a 16:00 doctor's appointment is reminded at 15:00 with
    # lead_minutes=60, and the message still says 16:00. Zero for everything
    # else, where the time IS the moment to act.
    lead_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Bounded follow-ups after the date, in days: [1, 3, 7]. Written ahead
    # like every other moment, and all cancelled the moment the person says it
    # is done. Empty means none. Only for intents where chasing makes sense.
    follow_up_days: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # Which preset filled the form ("passport"), if any. Only used to find
    # the preset's default reason when the user gave none; the engine never
    # reads it otherwise, and editing the reminder does not clear it.
    preset_id: Mapped[str | None] = mapped_column(String(60), nullable=True)

    # Copied from the person at creation, then owned by the reminder. The plan's
    # first trap: store the timezone here, compute in local, persist UTC. A
    # reminder must not silently change hour because the person moved.
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default="Asia/Kolkata"
    )

    # ---- How to reach them ----
    channel_ladder: Mapped[list] = mapped_column(
        JSON, nullable=False, default=lambda: list(DEFAULT_CHANNEL_LADDER)
    )
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)

    # How late is too late. Past this, an occurrence is marked missed instead of
    # firing — otherwise a three-hour outage delivers "time for your tablet" at
    # midnight. Per reminder, because medicine and a domain renewal disagree
    # about what counts as still useful.
    grace_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=120)

    # ---- Who to tell when it is missed ----
    # The caregiver feature: the son in Chennai hears that his mother did not
    # answer. Set from the creating user's email, and the only reason Phase 1
    # can honour "and the son is told" without a notifications system.
    notify_email: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # ---- Status ----
    is_paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Deleted, but not gone. The row stays because its past occurrences and
    # their delivery log are the answer to "was she reminded on the 9th?", and
    # deleting the rule is no reason to lose that. A deleted reminder is hidden
    # from every list, generates nothing, and is never claimed.
    #
    # Separate from is_paused on purpose: pausing is "not for now" and is meant
    # to be undone, deleting is "never again". One flag covering both would
    # make the resume button in the interface either wrong or dangerous.
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # How far occurrences have been generated. Lets the nightly top-up skip
    # reminders it has already covered instead of re-expanding every rule every
    # night. Advisory only: the unique index is what actually prevents
    # duplicates, so a wrong value here costs work, never correctness.
    generated_through: Mapped[date | None] = mapped_column(Date, nullable=True)

    # ---- Timestamps ----
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # ---- Relationships ----
    agent = relationship("Agent", back_populates="reminders")
    person = relationship("Person", back_populates="reminders")

    # The invoice this reminder is chasing, if it is a Vasool chase rather
    # than a Nudge reminder. Null for every Nudge row.
    #
    # Needed because what a chase message says — ₹4,500, invoice INV-2026-11,
    # the payment link — lives on the invoice, not here. viewonly, because the
    # link is owned by `invoices.reminder_id` and writing it from both ends is
    # how two rows end up disagreeing about which chase belongs to which bill.
    invoice = relationship(
        "Invoice",
        uselist=False,
        viewonly=True,
        primaryjoin="Reminder.id == foreign(Invoice.reminder_id)",
    )
    occurrences = relationship(
        "Occurrence",
        back_populates="reminder",
        cascade="all, delete-orphan",
    )

    # ---- Indexes ----
    __table_args__ = (
        Index("ix_reminders_agent_id", "agent_id"),
        Index("ix_reminders_person_id", "person_id"),
        Index("ix_reminders_is_paused", "is_paused"),
        Index("ix_reminders_schedule_kind", "schedule_kind"),
        # Created in migration a7d3f1b86c42 and deliberately kept in
        # b3736ee0b65d. Declared here so autogenerate and `alembic check`
        # stop offering to drop it: the tick and agenda read only live rows,
        # and this index is what keeps those queries small.
        Index(
            "ix_reminders_live",
            "agent_id",
            postgresql_where=text("deleted_at IS NULL AND is_paused IS false"),
        ),
    )

    @property
    def effective_intent(self) -> str:
        """
        What this reminder is for: its own intent, or what its category has
        always meant for reminders made before intents existed. Never loads a
        relationship, so it is safe to read anywhere.
        """
        from app.services.reminder_intents import default_intent_for

        return self.intent or default_intent_for(self.category)

    def __repr__(self) -> str:
        return (
            f"<Reminder(id={self.id}, title='{self.title}', "
            f"kind='{self.schedule_kind}', tz='{self.timezone}')>"
        )
