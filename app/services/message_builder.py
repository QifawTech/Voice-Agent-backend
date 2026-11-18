"""
Voice Agent Platform — Message Composition

What a reminder actually says. One module, so the wording of a product that
phones people at 21:00 is reviewable in one place rather than spread across
adapters.

Phase 1 wrote English only. Phase 3 adds the spoken wording — Tamil, Telugu,
Kannada and Malayalam — because a phone call is the first channel where the
words are the product. WhatsApp's wording is not free text at all: Meta
requires pre-approved templates with variable slots, so phase 4 fills slots
rather than composing sentences. Keeping composition separate from sending is
what makes both of those additions local changes.

A written reminder and a spoken one are not the same sentence. "Your BP tablet
expires in about 9 months. Use this link to close it" is fine in an email and
nonsense down a telephone, where there is no link and the listener cannot
re-read the sentence. So `build()` composes for the eye and `build_spoken()`
composes for the ear, and the call channel uses the second one.

The Indian-language wording below needs a native speaker to sign it off before
the first real call. It is written to be short, respectful and unambiguous, but
nobody on this side of the code can hear how it lands.

The tone rule, which holds for every channel: this is a service message, never
marketing. A reminder that reads like an advertisement is what gets a sender
reported, and a reported sender takes down every account on the platform.
"""

from dataclasses import dataclass

from app.models.occurrence import Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.services.answer_tokens import answer_url


@dataclass(frozen=True)
class Message:
    """A composed message, ready for whichever adapter is sending it."""

    subject: str
    body: str


# How each category refers to itself in a sentence. Small and explicit rather
# than clever: the whole value of a reminder is that it says the right thing.
_CATEGORY_LEAD = {
    "medicine": "It is time for your {title}.",
    "bill": "Your {title} is due.",
    "renewal": "Your {title} renews today.",
    "document": "Your {title} needs attention.",
    "business": "{title} is due today.",
    "personal": "A reminder: {title}.",
}


def expiry_phrase(offset_days: int | None) -> str | None:
    """
    How far off an expiry is, in words a person would use.

    "expires in 270 days" is technically correct and useless. Nine months is
    the unit someone thinks in when deciding whether to start a passport
    renewal.
    """
    if offset_days is None:
        return None
    if offset_days == 0:
        return "expires today"
    if offset_days == 1:
        return "expires tomorrow"
    if offset_days < 45:
        return f"expires in {offset_days} days"

    months = round(offset_days / 30)
    if months < 12:
        return f"expires in about {months} months"

    years = offset_days / 365
    if 0.9 <= years <= 1.1:
        return "expires in about a year"
    return f"expires in about {round(years, 1)} years"


def build(
    *,
    reminder: Reminder,
    person: Person,
    occurrence: Occurrence,
    channel: str,
) -> Message:
    """
    Compose the message for one occurrence on one channel.

    `channel` decides the shape. A call is composed for the ear by
    `build_spoken` and never gets the email's links or footer: there is nothing
    to click on a telephone, and reading "dash dash dash" to an 82-year-old is
    not a reminder.
    """
    if channel == "call":
        spoken = build_spoken(
            reminder=reminder, person=person, occurrence=occurrence
        )
        # Subject and body here are what the delivery log and the dashboard
        # show for this attempt. The agent gets the full SpokenScript; this is
        # the human-readable record of what was said.
        return Message(subject=f"Call: {reminder.title}", body=spoken.opening)

    title = reminder.title
    when = occurrence.local_due_at.strftime("%H:%M")

    phrase = expiry_phrase(occurrence.offset_days)
    if phrase:
        lead = f"Your {title} {phrase}."
    else:
        lead = _CATEGORY_LEAD.get(
            reminder.category, _CATEGORY_LEAD["personal"]
        ).format(title=title)

    lines = [f"Hello {person.name},", "", lead]

    if reminder.notes:
        lines += ["", reminder.notes]

    if channel == "email":
        lines += [
            "",
            "When you have done it, use this link and the reminder will close:",
            answer_url(occurrence.id, "done"),
            "",
            "Not now? This link puts it off for an hour:",
            answer_url(occurrence.id, "snooze"),
        ]

    lines += [
        "",
        "---",
        f"Scheduled for {when}. You are receiving this because this reminder "
        "was set up for you.",
    ]

    subject = f"{title} — {phrase}" if phrase else f"Reminder: {title}"

    return Message(subject=subject, body="\n".join(lines))


def build_missed_notice(
    *, reminder: Reminder, person: Person, occurrence: Occurrence
) -> Message:
    """
    The message to whoever set the reminder up, when nobody answered.

    This is the caregiver feature, and the thing being paid for. A son in
    Chennai does not need to be told his mother took her tablet; he needs to
    be told when she did not.
    """
    when = occurrence.local_due_at.strftime("%d %b at %H:%M")
    attempts = occurrence.attempt_no + 1

    body = "\n".join(
        [
            f"{person.name} did not answer the reminder for {reminder.title}.",
            "",
            f"Due {when}. Tried {attempts} "
            f"{'time' if attempts == 1 else 'times'} and got no answer.",
            "",
            "Nothing further will be sent for this one.",
        ]
    )

    return Message(
        subject=f"No answer: {reminder.title} for {person.name}",
        body=body,
    )


# ──────────────────────────────────────────────────────────────────────
# Spoken wording — phase 3, the call channel
# ──────────────────────────────────────────────────────────────────────
#
# One opening sentence per language per shape of reminder. Three shapes, not
# thirty: in English "your electricity bill" and "your BP tablet" take the same
# verb, but in Tamil one is கட்ட (to pay) and the other எடுக்க (to take), and
# using the wrong one makes the sentence sound machine-made. That difference is
# the whole reason this is a table rather than one template.
#
# The languages are exactly the five the voice pipeline already supports
# (SARVAM_LANGUAGE_MAP in livekit_agent.py). A language with no entry falls
# back to English rather than failing, because a reminder in the wrong language
# still reminds, and silence does not.

SPOKEN_LANGUAGES = ("english", "tamil", "telugu", "kannada", "malayalam")

# Which shape each reminder category speaks as.
_SPOKEN_SHAPE = {
    "medicine": "take",
    "bill": "pay",
    "business": "pay",
    "renewal": "generic",
    "document": "generic",
    "personal": "generic",
}

_SPOKEN_LEAD: dict[str, dict[str, str]] = {
    "english": {
        "take": "{name}, it is time to take your {title}.",
        "pay": "{name}, your {title} is due today.",
        "generic": "{name}, this is a reminder about your {title}.",
    },
    "tamil": {
        "take": "{name}, {title} எடுக்கற நேரம்.",
        "pay": "{name}, {title} கட்ட வேண்டிய நேரம்.",
        "generic": "{name}, {title} பத்தி ஒரு நினைவூட்டல்.",
    },
    "telugu": {
        "take": "{name}, {title} వేసుకునే సమయం.",
        "pay": "{name}, {title} కట్టాల్సిన సమయం.",
        "generic": "{name}, {title} గురించి ఒక రిమైండర్.",
    },
    "kannada": {
        "take": "{name}, {title} ತೆಗೆದುಕೊಳ್ಳುವ ಸಮಯ.",
        "pay": "{name}, {title} ಕಟ್ಟಬೇಕಾದ ಸಮಯ.",
        "generic": "{name}, {title} ಬಗ್ಗೆ ಒಂದು ಜ್ಞಾಪನೆ.",
    },
    "malayalam": {
        "take": "{name}, {title} കഴിക്കേണ്ട സമയമായി.",
        "pay": "{name}, {title} അടയ്‌ക്കേണ്ട സമയമായി.",
        "generic": "{name}, {title} സംബന്ധിച്ച ഒരു ഓർമ്മപ്പെടുത്തൽ.",
    },
}

# What the agent says once the person has confirmed. Fixed wording rather than
# anything the model composes: this is the sentence that tells someone their
# medicine is recorded, and it must mean the same thing every single night.
_SPOKEN_CONFIRM_DONE: dict[str, str] = {
    "english": "Good. I have marked it done. Thank you.",
    "tamil": "சரி, முடிஞ்சதா குறிச்சுட்டேன். நன்றி.",
    "telugu": "సరే, పూర్తయినట్టు గుర్తు పెట్టాను. ధన్యవాదాలు.",
    "kannada": "ಸರಿ, ಮುಗಿದಿದೆ ಎಂದು ಗುರುತಿಸಿದ್ದೇನೆ. ಧನ್ಯವಾದ.",
    "malayalam": "ശരി, കഴിഞ്ഞതായി രേഖപ്പെടുത്തി. നന്ദി.",
}

_SPOKEN_CONFIRM_SNOOZE: dict[str, str] = {
    "english": "No problem. I will call you again in an hour.",
    "tamil": "பரவாயில்லை. ஒரு மணி நேரத்துல மறுபடி கூப்பிடுறேன்.",
    "telugu": "ఫర్వాలేదు. ఒక గంటలో మళ్ళీ కాల్ చేస్తాను.",
    "kannada": "ಪರವಾಗಿಲ್ಲ. ಒಂದು ಗಂಟೆಯಲ್ಲಿ ಮತ್ತೆ ಕರೆ ಮಾಡುತ್ತೇನೆ.",
    "malayalam": "കുഴപ്പമില്ല. ഒരു മണിക്കൂറിനു ശേഷം വീണ്ടും വിളിക്കാം.",
}

# Said when the line opens, before anything else, so a person who picked up a
# call from an unknown number knows in two seconds that it is not a sales call.
_SPOKEN_WHO: dict[str, str] = {
    "english": "a reminder call",
    "tamil": "ஒரு நினைவூட்டல் அழைப்பு",
    "telugu": "ఒక రిమైండర్ కాల్",
    "kannada": "ಒಂದು ಜ್ಞಾಪನೆ ಕರೆ",
    "malayalam": "ഒരു ഓർമ്മപ്പെടുത്തൽ വിളി",
}


def spoken_language(language: str | None) -> str:
    """
    The language to speak in, as the voice pipeline names them.

    Unknown or missing falls back to English. A reminder delivered in the wrong
    language is a poor reminder; a reminder not delivered is a missed tablet.
    """
    lang = (language or "").strip().lower()
    return lang if lang in _SPOKEN_LEAD else "english"


@dataclass(frozen=True)
class SpokenScript:
    """
    Everything the call needs to say, decided before the call is placed.

    Composed here rather than left to the model on the call, because the
    opening line is the one sentence that must be right: it is what an elderly
    person hears from an unknown number at 21:00, and the moment at which they
    decide whether to listen or hang up.
    """

    language: str
    opening: str          # the first thing said, verbatim
    facts: str            # what the agent may refer to, as plain lines
    confirm_done: str     # said after mark_done succeeds
    confirm_snooze: str   # said after snooze succeeds


def build_spoken(
    *, reminder: Reminder, person: Person, occurrence: Occurrence
) -> SpokenScript:
    """
    Compose the reminder for the ear.

    Differs from `build()` in three ways, and each one is a thing that goes
    wrong when a written message is read down a phone line:

      no links       there is nothing to click on a phone call
      no headers     "---" and "Scheduled for 21:00" are not sentences
      short numbers  "expires in about 9 months", never "in 270 days"
    """
    language = spoken_language(person.language)
    shape = _SPOKEN_SHAPE.get(reminder.category, "generic")

    # An expiry speaks as a warning, not as a due date: a passport that expires
    # in nine months is not something to do tonight, and saying "it is time to"
    # about it would be wrong.
    phrase = expiry_phrase(occurrence.offset_days)
    if phrase:
        opening = _expiry_opening(language, person.name, reminder.title, phrase)
    else:
        opening = _SPOKEN_LEAD[language][shape].format(
            name=person.name, title=reminder.title
        )

    fact_lines = [
        f"The person's name is {person.name}.",
        f"The reminder is: {reminder.title}.",
        f"It was scheduled for {occurrence.local_due_at.strftime('%H:%M')} today.",
    ]
    if phrase:
        fact_lines.append(f"It {phrase}.")
    if reminder.notes:
        fact_lines.append(f"Extra note from whoever set it up: {reminder.notes}")

    return SpokenScript(
        language=language,
        opening=opening,
        facts="\n".join(fact_lines),
        confirm_done=_SPOKEN_CONFIRM_DONE.get(
            language, _SPOKEN_CONFIRM_DONE["english"]
        ),
        confirm_snooze=_SPOKEN_CONFIRM_SNOOZE.get(
            language, _SPOKEN_CONFIRM_SNOOZE["english"]
        ),
    )


def _expiry_opening(language: str, name: str, title: str, phrase: str) -> str:
    """
    The opening line for an expiry warning.

    English keeps `expiry_phrase`'s wording. The Indian languages do not try to
    translate "expires in about 9 months" — a rendered number of months in four
    scripts is four more things to get wrong — so they name the document and say
    it needs renewing, and the agent gives the detail if asked.
    """
    if language == "english":
        return f"{name}, your {title} {phrase}."

    renewal = {
        "tamil": "{name}, உங்க {title} புதுப்பிக்க வேண்டிய நேரம் வந்துட்டு.",
        "telugu": "{name}, మీ {title} రెన్యూ చేయాల్సిన సమయం వచ్చింది.",
        "kannada": "{name}, ನಿಮ್ಮ {title} ನವೀಕರಿಸಬೇಕಾದ ಸಮಯ ಬಂದಿದೆ.",
        "malayalam": "{name}, നിങ്ങളുടെ {title} പുതുക്കേണ്ട സമയമായി.",
    }
    return renewal[language].format(name=name, title=title)
