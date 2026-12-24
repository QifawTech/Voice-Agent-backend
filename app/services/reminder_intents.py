"""
Voice Agent Platform — Reminder intents (what the person is meant to do)

The problem
-----------
"Your passport is due on 12 Mar 2027" is wrong. A passport is not due; it needs
renewing, months ahead. "Your flight is due" is wrong too, and so is "Your
birthday is still pending". Every one of those came from the same mistake: the
platform knew WHEN a reminder fires but not WHAT it is for, so it said the same
sentence about everything.

The fix
-------
Each reminder now carries an intent: pay, renew, attend, depart, celebrate and
so on. The intent decides three things, and only these three:

    the wording     which sentence fits (used by the WhatsApp resolver, email
                    and voice)
    the follow-up   whether chasing after the date makes sense at all. Asking
                    "is the electricity bill paid?" three days late is useful;
                    asking whether a flight that left yesterday was caught is not.
    the answer      whether we wait for a reply. A birthday reminder or an
                    auto-debit notice is information: delivering it is the whole
                    job, and ringing someone because they did not reply to
                    "your SIP is debited on the 5th" is nagging.

Intent is separate from everything else on purpose:

    category        which shelf it sits on (health, finance, vehicle...)
    schedule        once, repeating, or a date with warnings
    stage           advance, due or overdue, worked out per moment
    channel         call, WhatsApp, email

An electricity bill is category=bills, intent=pay, schedule=repeating. A
passport is category=documents, intent=renew, schedule=expiry. Nothing is forced
to be one type.

What "done" means, and what it never assumes
--------------------------------------------
Nothing here marks anything done on its own. A payment, a delivery or an
auto-debit is never assumed to have happened because the date passed or nobody
replied. Only the person saying so (button, link, call, dashboard) closes a
moment. No reply is recorded as no reply, not as "not done".
"""

from dataclasses import dataclass, field

# The shelf a reminder sits on. Open, not an enum: a new domain is a new word,
# not a code change. These are the suggestions the interface offers; the
# legacy six (bill, medicine, renewal, document, business, personal) stay valid
# because existing reminders use them.
SUGGESTED_CATEGORIES = (
    "personal",
    "health",
    "medicine",
    "bills",
    "finance",
    "documents",
    "subscriptions",
    "family",
    "home",
    "vehicle",
    "education",
    "career",
    "travel",
    "shopping",
    "business",
    # legacy
    "bill",
    "renewal",
    "document",
)

# Extra fields an intent can use. The form shows only these, plus the basics
# every reminder has (title, person, schedule, time, channels).
FIELD_AMOUNT = "amount"            # with currency
FIELD_REASON = "reason"            # why this reminder matters
FIELD_INSTRUCTIONS = "instructions"  # e.g. the prescribed dose, word for word
FIELD_LEAD = "lead_minutes"        # send this long before the event time


@dataclass(frozen=True)
class Intent:
    key: str
    label: str
    # Wait for a reply, and escalate along the channel ladder if none comes.
    # False for pure information: delivering it once is the job.
    needs_answer: bool
    # Bounded follow-ups after the date are allowed.
    allows_overdue: bool
    fields: tuple[str, ...] = field(default_factory=tuple)
    # Offered by the interface and the API; 'collect' is Vasool's own.
    creatable: bool = True


INTENTS: dict[str, Intent] = {
    i.key: i
    for i in (
        Intent("take", "Take medicine", needs_answer=True, allows_overdue=False,
               fields=(FIELD_INSTRUCTIONS,)),
        Intent("do", "Do a task or habit", needs_answer=True, allows_overdue=True,
               fields=(FIELD_INSTRUCTIONS,)),
        Intent("custom", "Custom reminder", needs_answer=True, allows_overdue=True,
               fields=(FIELD_INSTRUCTIONS, FIELD_REASON)),
        Intent("pay", "Make a payment", needs_answer=True, allows_overdue=True,
               fields=(FIELD_AMOUNT, FIELD_INSTRUCTIONS)),
        Intent("auto_debit", "Upcoming auto-debit", needs_answer=False, allows_overdue=False,
               fields=(FIELD_AMOUNT,)),
        Intent("renew", "Renew something", needs_answer=True, allows_overdue=True,
               fields=(FIELD_REASON, FIELD_AMOUNT)),
        Intent("expire", "Something expires", needs_answer=False, allows_overdue=False,
               fields=(FIELD_REASON,)),
        Intent("cancel", "Cancellation deadline", needs_answer=True, allows_overdue=False,
               fields=(FIELD_REASON,)),
        Intent("submit", "Deadline to meet", needs_answer=True, allows_overdue=True,
               fields=(FIELD_REASON, FIELD_INSTRUCTIONS)),
        Intent("attend", "Appointment or event", needs_answer=True, allows_overdue=False,
               fields=(FIELD_LEAD, FIELD_INSTRUCTIONS)),
        Intent("depart", "Departure (flight, train, bus)", needs_answer=False,
               allows_overdue=False, fields=(FIELD_LEAD, FIELD_INSTRUCTIONS)),
        Intent("health_check", "Health checkup or vaccination", needs_answer=True,
               allows_overdue=True, fields=(FIELD_INSTRUCTIONS,)),
        Intent("service", "Maintenance or servicing", needs_answer=True, allows_overdue=True,
               fields=(FIELD_INSTRUCTIONS,)),
        Intent("refill", "Refill or restock", needs_answer=True, allows_overdue=True,
               fields=(FIELD_INSTRUCTIONS,)),
        Intent("celebrate", "Birthday or occasion", needs_answer=False, allows_overdue=False),
        Intent("mature", "Investment matures", needs_answer=False, allows_overdue=False,
               fields=(FIELD_AMOUNT, FIELD_REASON)),
        Intent("deliver", "Expected delivery", needs_answer=False, allows_overdue=False),
        Intent("follow_up", "Follow up with someone", needs_answer=True, allows_overdue=True,
               fields=(FIELD_REASON, FIELD_AMOUNT)),
        Intent("collect", "Collect a payment (Vasool)", needs_answer=True,
               allows_overdue=True, fields=(FIELD_AMOUNT,), creatable=False),
    )
}

CREATABLE_INTENTS = tuple(k for k, v in INTENTS.items() if v.creatable)

# Reminders made before intents existed have only a category. This is the
# intent each one has always behaved as. Used to read old rows, never written
# back, so an old reminder keeps doing exactly what it did.
_LEGACY_CATEGORY_INTENT = {
    "medicine": "take",
    "bill": "pay",
    "renewal": "renew",
    "document": "renew",
    "business": "pay",
    "personal": "do",
}

# Follow-ups after the date: at most this many, at most this far out. "It never
# chases forever" holds for overdue too.
MAX_FOLLOW_UPS = 5
MAX_FOLLOW_UP_DAYS = 90

# The longest an event-time lead can be. A day or more ahead is an advance
# warning (warn_before_days), not a lead.
MAX_LEAD_MINUTES = 24 * 60 - 1

DEFAULT_CURRENCY = "INR"


def default_intent_for(category: str | None) -> str:
    """The intent a category implies when none was chosen."""
    return _LEGACY_CATEGORY_INTENT.get((category or "").lower(), "do")


def effective_intent(reminder) -> str:
    """
    What this reminder is for. Its own intent if set, otherwise what its
    category has always meant. A Vasool chase is always 'collect'.
    """
    if getattr(reminder, "invoice", None) is not None:
        return "collect"
    return getattr(reminder, "intent", None) or default_intent_for(
        getattr(reminder, "category", None)
    )


def needs_answer(reminder) -> bool:
    """Whether the engine should wait for a reply and escalate without one."""
    intent = INTENTS.get(effective_intent(reminder))
    return True if intent is None else intent.needs_answer


def allows_overdue(intent_key: str) -> bool:
    intent = INTENTS.get(intent_key)
    return bool(intent and intent.allows_overdue)
