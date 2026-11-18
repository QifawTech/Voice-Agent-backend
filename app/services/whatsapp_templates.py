"""
Voice Agent Platform — WhatsApp Templates (phase 4)

The problem: WhatsApp will not let you write the message.

Every other channel composes a sentence at send time. WhatsApp does not. A
message a business starts — rather than one replying inside a 24-hour window —
can only use wording Meta approved in advance, with numbered blanks for the
bits that change. So this module is not a message builder. It is the list of
sentences already approved, and the code that fills their blanks.

Why that shapes the whole phase: approval takes two to four weeks, runs
outside anyone's control, and happens once per language. Submitting the wrong
set is not a bug you fix in an afternoon — it is another two to four weeks. So
the list below is deliberately wider than what the engine can send today: the
three money templates are here so they can be submitted in the same batch and
be approved and waiting when Vasool needs them, rather than starting the clock
again in phase 5.

What is sendable today, and the gap that decides it
---------------------------------------------------
Three of the four templates in the build plan need an amount — "Amount: {{3}}",
"renews on {{2}} for {{3}}", "is ₹{{4}}". A Nudge reminder has no amount. The
`reminders` table stores a title, a category, a schedule and a timezone, and
nothing anywhere holds a rupee figure, because a reminder to take a tablet does
not have one.

Rather than add a column nobody asked for, or send "Amount: " with a blank
after it — which Meta rejects, since empty parameters fail template validation
— phase 4 sends the two templates whose blanks it can actually fill:

    medicine_due   a medicine reminder
    reminder_due   everything else

`reminder_due` is the one template here that is not in the build plan. It
exists because without it a bill reminder has nothing it can legally say over
WhatsApp. Its wording is the plan's `bill_due` with the amount removed.

Tone, which is not decoration
-----------------------------
Every one of these is a service message to someone who asked to be reminded,
and never marketing. Meta scores quality per sending number, and on the shared
number a single account's "report spam" taps take down every other account
sending through it. That risk is why the wording is flat and short.
"""

from dataclasses import dataclass
from datetime import datetime

from app.models.occurrence import Occurrence
from app.models.person import Person
from app.models.reminder import Reminder

# Meta approves a template per language, and names the languages its own way.
# Our `people.language` holds the voice pipeline's names ("tamil"), so the two
# have to be mapped. A language with no entry falls back to English, matching
# `spoken_language()` in message_builder: a reminder in the wrong language
# still reminds, and silence does not.
_META_LANGUAGE = {
    "english": "en",
    "tamil": "ta",
    "telugu": "te",
    "kannada": "kn",
    "malayalam": "ml",
}


def meta_language(language: str | None) -> str:
    """The language code Meta knows this person's language by."""
    return _META_LANGUAGE.get((language or "").strip().lower(), "en")


@dataclass(frozen=True)
class TemplateButton:
    """
    One quick-reply button, as approved and as answered.

    `label` is fixed at approval time and cannot be changed by code — it is
    recorded here only so the submission and the handler cannot drift apart.
    `action` is what a tap means to us, and it is what the payload carries
    back through the webhook.
    """

    label: str
    action: str  # "done" | "snooze" | "paid" | "said_paid" | "stop"


@dataclass(frozen=True)
class TemplateSpec:
    """One approved template: its wording, its blanks and its buttons."""

    name: str
    body: str
    slots: int
    buttons: tuple[TemplateButton, ...]
    # False for the templates submitted now but not fillable until Vasool has
    # invoices with amounts on them.
    sendable_today: bool


# The submission list. Everything here goes to Meta in one batch, in all five
# languages. Keep this the only place these strings exist.
TEMPLATES: dict[str, TemplateSpec] = {
    "medicine_due": TemplateSpec(
        name="medicine_due",
        body="Time for your {{1}}.",
        slots=1,
        buttons=(
            TemplateButton("Taken", "done"),
            TemplateButton("Snooze 1 hour", "snooze"),
        ),
        sendable_today=True,
    ),
    # Not in the build plan. The plan's bill_due with the amount removed, because
    # a Nudge reminder has no amount to put there. See the module docstring.
    "reminder_due": TemplateSpec(
        name="reminder_due",
        body="Your {{1}} is due on {{2}}.",
        slots=2,
        buttons=(
            TemplateButton("Done", "done"),
            TemplateButton("Remind me later", "snooze"),
        ),
        sendable_today=True,
    ),
    "bill_due": TemplateSpec(
        name="bill_due",
        body="Your {{1}} is due on {{2}}. Amount: {{3}}.",
        slots=3,
        buttons=(
            TemplateButton("Paid", "done"),
            TemplateButton("Remind me later", "snooze"),
        ),
        sendable_today=False,
    ),
    "renewal_due": TemplateSpec(
        name="renewal_due",
        body="{{1}} renews on {{2}} for {{3}}.",
        slots=3,
        buttons=(
            TemplateButton("Got it", "done"),
            TemplateButton("Cancel reminder", "stop"),
        ),
        sendable_today=False,
    ),
    "invoice_due": TemplateSpec(
        name="invoice_due",
        body="Hi {{1}}, your {{2}} bill from {{3}} is ₹{{4}}, due {{5}}.",
        slots=5,
        buttons=(
            TemplateButton("Pay now", "paid"),
            TemplateButton("Already paid", "said_paid"),
        ),
        sendable_today=False,
    ),
}


@dataclass(frozen=True)
class TemplateMessage:
    """A filled template, ready for the adapter to post to Meta."""

    name: str
    language: str
    params: tuple[str, ...]
    # One payload per quick-reply button, in button order. Each carries the
    # occurrence id, so a tap three hours later still closes the right moment
    # rather than whatever is due now.
    button_payloads: tuple[str, ...]

    def preview(self) -> str:
        """The message as the person will read it. For logs and tests only."""
        text = TEMPLATES[self.name].body
        for i, value in enumerate(self.params, start=1):
            text = text.replace("{{%d}}" % i, value)
        return text


def button_payload(action: str, occurrence_id) -> str:
    """
    What one tap sends back.

    The occurrence id travels in the payload because a reply is not
    necessarily about the newest reminder. Someone may answer at 23:00 a
    message sent at 21:00, by which time another reminder has gone out. Without
    the id in hand the server would have to guess which moment was meant, and
    guessing wrong marks the wrong tablet as taken.

    Meta caps a quick-reply payload at 128 characters; this is at most 46.
    """
    return f"{action}:{occurrence_id}"


def parse_payload(payload: str) -> tuple[str, str] | None:
    """
    Read a payload back. Returns (action, occurrence_id), or None if malformed.

    Never raises. This parses a string that arrived over the internet, and the
    webhook's job is to ignore what it cannot understand rather than to fail.
    """
    if not payload or ":" not in payload:
        return None
    action, _, occurrence_id = payload.partition(":")
    if not action or not occurrence_id:
        return None
    return action, occurrence_id


def _format_date(moment: datetime) -> str:
    """
    The due date as a person would read it: "20 Nov 2026".

    Deliberately the same string in every language. Meta template parameters
    are plain text, so a Tamil month name would have to be built here, and a
    half-translated sentence reads worse than a numeric date that everybody
    can parse. The sentence around it is already in their language.
    """
    return f"{moment.day} {moment:%b} {moment.year}"


def build_template(
    *,
    person: Person,
    reminder: Reminder,
    occurrence: Occurrence,
) -> TemplateMessage:
    """
    Pick the template this reminder can legally send, and fill it.

    Only two are reachable today and the choice between them is the category:
    "Time for your BP tablet." is right for medicine and wrong for an
    electricity bill, which needs to say when it is due.
    """
    language = meta_language(person.language)

    if reminder.category == "medicine":
        spec = TEMPLATES["medicine_due"]
        params = (reminder.title,)
    else:
        spec = TEMPLATES["reminder_due"]
        params = (reminder.title, _format_date(occurrence.local_due_at))

    return TemplateMessage(
        name=spec.name,
        language=language,
        params=params,
        button_payloads=tuple(
            button_payload(b.action, occurrence.id) for b in spec.buttons
        ),
    )


def action_for(template_name: str, button_index: int) -> str | None:
    """Which action a given button on a given template means."""
    spec = TEMPLATES.get(template_name)
    if spec is None or button_index >= len(spec.buttons):
        return None
    return spec.buttons[button_index].action


# Words that mean "stop messaging me", in the five languages the platform
# speaks plus the ones Meta's own clients suggest. Matched case-insensitively
# against the whole message, not as a substring: "I will stop by the chemist"
# is not an opt-out, and treating it as one silently ends every reminder that
# person has, medicine included.
STOP_WORDS = frozenset(
    {
        "stop",
        "unsubscribe",
        "cancel",
        "quit",
        "end",
        "நிறுத்து",      # Tamil
        "ఆపు",           # Telugu
        "ನಿಲ್ಲಿಸಿ",        # Kannada
        "നിർത്തുക",      # Malayalam
    }
)


def is_stop_word(text: str | None) -> bool:
    """Whether an inbound message is asking us to stop."""
    if not text:
        return False
    return text.strip().strip(".!").casefold() in STOP_WORDS
