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
from app.services import intent_wording
from app.services.answer_tokens import answer_url
from app.services.call_style import CallStyle, read_call_style, render_opening


def call_style_of(reminder: Reminder) -> CallStyle:
    """
    The owner's call style, from the agent that owns this reminder.

    The engine loads the agent with the reminder; getattr keeps a test fixture
    without one working, in the default style.
    """
    agent = getattr(reminder, "agent", None)
    return read_call_style(getattr(agent, "voice_config", None) if agent else None)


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

    A reminder with an invoice behind it is a Vasool chase, and says something
    different in a different voice — see `build_chase`. Routing on the invoice
    rather than on a flag means a chase cannot accidentally be worded as a
    Nudge reminder: there is nowhere for the two to disagree.
    """
    if getattr(reminder, "invoice", None) is not None:
        return build_chase(
            reminder=reminder, person=person, occurrence=occurrence, channel=channel
        )

    if channel == "call":
        spoken = build_spoken(
            reminder=reminder,
            person=person,
            occurrence=occurrence,
            call_style=call_style_of(reminder),
        )
        # Subject and body here are what the delivery log and the dashboard
        # show for this attempt. The agent gets the full SpokenScript; this is
        # the human-readable record of what was said.
        return Message(subject=f"Call: {reminder.title}", body=spoken.opening)

    if getattr(reminder, "intent", None):
        return _build_by_intent(
            reminder=reminder, person=person, occurrence=occurrence, channel=channel
        )

    title = reminder.title
    when = occurrence.local_due_at.strftime("%H:%M")

    phrase = expiry_phrase(occurrence.offset_days)
    if phrase:
        # Name the real expiry date, not just "in about 9 months": the person
        # needs the deadline itself to plan the renewal.
        if reminder.due_date is not None and occurrence.offset_days:
            lead = f"Your {title} {phrase}, on {reminder.due_date:%d %b %Y}."
        else:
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


def _build_by_intent(
    *,
    reminder: Reminder,
    person: Person,
    occurrence: Occurrence,
    channel: str,
) -> Message:
    """
    The written message for a reminder that has an intent (pay, renew,
    attend...). Same layout as the legacy one; the sentences come from
    intent_wording, which knows the stage (advance, due, overdue).
    """
    # Written in Tamil for a Tamil speaker; every other language keeps the
    # English email it had before, until its wording is written and checked.
    language = "tamil" if spoken_language(person.language) == "tamil" else "english"
    words = _EMAIL_WORDS[language]
    lines = [
        words["hello"].format(name=person.name),
        "",
        intent_wording.lead_sentence(reminder, occurrence, language),
    ]
    details = intent_wording.detail_lines(reminder, language)
    if details:
        lines += [""] + details
    if reminder.notes:
        lines += ["", reminder.notes]

    if channel == "email":
        if intent_wording_needs_answer(reminder):
            lines += [
                "",
                words["done"],
                answer_url(occurrence.id, "done"),
                "",
                words["snooze"],
                answer_url(occurrence.id, "snooze"),
            ]
        else:
            lines += ["", words["no_reply"]]

    lines += ["", "---", words["footer"].format(at=f"{occurrence.local_due_at:%H:%M}")]
    return Message(
        subject=intent_wording.subject(reminder, occurrence, language),
        body="\n".join(lines),
    )


_EMAIL_WORDS = {
    "english": {
        "hello": "Hello {name},",
        "done": "When you have done it, use this link and the reminder will close:",
        "snooze": "Not now? This link puts it off for an hour:",
        "no_reply": "No reply is needed.",
        "footer": "Scheduled for {at}. You are receiving this because this reminder "
        "was set up for you.",
    },
    "tamil": {
        "hello": "வணக்கம் {name},",
        "done": "முடிந்ததும் இந்த இணைப்பைத் தட்டவும். நினைவூட்டல் மூடப்படும்:",
        "snooze": "இப்போது முடியவில்லையா? இந்த இணைப்பு ஒரு மணி நேரம் தள்ளி வைக்கும்:",
        "no_reply": "பதில் அனுப்பத் தேவையில்லை.",
        "footer": "நேரம்: {at}. இந்த நினைவூட்டல் உங்களுக்காக அமைக்கப்பட்டதால் "
        "இதைப் பெறுகிறீர்கள்.",
    },
}


def intent_wording_needs_answer(reminder: Reminder) -> bool:
    from app.services.reminder_intents import needs_answer

    return needs_answer(reminder)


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


# The two-letter code for each language we speak, so a person stored as "ta"
# is rung in Tamil rather than quietly in English.
#
# The problem this prevents: `Person.language` is documented in the model as
# "en" | "ta" | "te" | "kn" | "ml", and the API's own default is "en", but the
# table above is keyed by full name. A person created through the API with
# "ta" therefore matched nothing, fell through to English, and Amma was rung
# in a language she does not speak — with no error logged anywhere, because
# falling back is the designed behaviour for a language we genuinely cannot
# speak. Accepting both spellings is what makes that silence safe.
_ISO_TO_SPOKEN = {
    "en": "english",
    "ta": "tamil",
    "te": "telugu",
    "kn": "kannada",
    "ml": "malayalam",
}


def spoken_language(language: str | None) -> str:
    """
    The language to speak in, as the voice pipeline names them.

    Accepts either spelling — "tamil" or "ta" — because the model, the API
    schema and the dashboard have not always agreed on which to store.

    Unknown or missing falls back to English. A reminder delivered in the wrong
    language is a poor reminder; a reminder not delivered is a missed tablet.
    """
    lang = (language or "").strip().lower()
    lang = _ISO_TO_SPOKEN.get(lang, lang)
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
    *,
    reminder: Reminder,
    person: Person,
    occurrence: Occurrence,
    call_style: CallStyle | None = None,
) -> SpokenScript:
    """
    Compose the reminder for the ear.

    Differs from `build()` in three ways, and each one is a thing that goes
    wrong when a written message is read down a phone line:

      no links       there is nothing to click on a phone call
      no headers     "---" and "Scheduled for 21:00" are not sentences
      short numbers  "expires in about 9 months", never "in 270 days"

    `call_style` carries the owner's own opening sentence, if they wrote one
    for this person's language (app/services/call_style.py). It replaces the
    built-in sentence for every reminder on the agent except a payment chase,
    whose opening has to say who is owed and how much.
    """
    language = spoken_language(person.language)
    by_intent = bool(getattr(reminder, "intent", None)) and getattr(
        reminder, "invoice", None
    ) is None
    if by_intent:
        shape = intent_wording.spoken_shape(reminder.effective_intent, occurrence.stage)
    else:
        shape = _SPOKEN_SHAPE.get(reminder.category, "generic")

    # A Vasool chase opens by saying who is calling and then what is owed.
    # Everything after the opening — the tools, the silence detection, the
    # hang-up — is identical, which is why this is one line and not a second
    # call script.
    chase_opening = (
        build_chase_spoken_opening(
            reminder=reminder, person=person, occurrence=occurrence
        )
        if getattr(reminder, "invoice", None) is not None
        else None
    )

    # An expiry speaks as a warning, not as a due date: a passport that expires
    # in nine months is not something to do tonight, and saying "it is time to"
    # about it would be wrong.
    phrase = None if by_intent else expiry_phrase(occurrence.offset_days)
    own_opening = (call_style.openings.get(language) if call_style else None) or ""
    if chase_opening is not None:
        opening = chase_opening
    elif own_opening:
        # The owner's sentence. An expiry's detail ("in about 9 months") is
        # still in THE FACTS below, so the agent can give it when asked.
        opening = render_opening(own_opening, name=person.name, reminder=reminder.title)
    elif by_intent and language == "english":
        # "Amma. Your gas bill payment is due today." The sentence keeps its
        # capital: lowering it would also lower a name such as "Priya's".
        opening = f"{person.name}. " + intent_wording.lead_sentence(reminder, occurrence)
    elif by_intent and language == "tamil":
        # Spoken Tamil, by intent and stage: "அம்மா, கார் காப்பீடு இன்னும்
        # 3 நாள்ல புதுப்பிக்கணும்." The full date is in the facts below.
        opening = intent_wording.spoken_lead(reminder, occurrence, person.name, language)
    elif phrase:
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
    if by_intent:
        # The full sentence and details, so the agent can answer in the
        # person's language even when the opening was the generic one.
        fact_lines.append(
            "What this reminder says: "
            + intent_wording.lead_sentence(reminder, occurrence)
        )
        fact_lines.extend(intent_wording.detail_lines(reminder))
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


# ──────────────────────────────────────────────────────────────────────
# Chase wording — phase 5, Vasool
# ──────────────────────────────────────────────────────────────────────
#
# The problem: the same four facts, sent at the wrong temperature, cost the
# business the customer.
#
# Kumar owes ₹4,500. Three days before it is due, a polite note gets it paid.
# The same polite note seven days late gets ignored. A firm note three days
# EARLY gets the business reported and the sender blocked — and on a shared
# WhatsApp number that takes down every other business on the platform.
#
# So the facts never change and the temperature does. That is the whole of
# what `tone` on an occurrence is for.
#
#     friendly   before and on the due date
#     neutral    a few days late — stating a fact, not accusing
#     firm       a week late — direct, still not threatening
#
# There is no fourth, angrier tone, and there is deliberately no mention of
# consequences, legal or otherwise. A platform that lets one business threaten
# people is a platform that gets every business on it blocked.

_CHASE_LEAD = {
    "friendly": "Just a reminder — your {what} of {amount} is due on {due}.",
    "neutral": "Your {what} of {amount} was due on {due} and is still showing as unpaid.",
    "firm": "Your {what} of {amount} is now {days} days overdue.",
}

_CHASE_SUBJECT = {
    "friendly": "{business}: {what} due {due}",
    "neutral": "{business}: {what} is overdue",
    "firm": "{business}: {what} — {days} days overdue",
}


def format_rupees(amount) -> str:
    """
    An amount as an Indian reader expects it: ₹1,24,500 rather than ₹124,500.

    Lakhs are grouped in twos after the first three digits. Getting this wrong
    is a small thing that makes a message look foreign, and a message that
    looks foreign looks like a scam.
    """
    whole = int(round(float(amount)))
    text = str(abs(whole))
    if len(text) > 3:
        head, tail = text[:-3], text[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        text = ",".join(parts) + "," + tail
    return ("-" if whole < 0 else "") + "₹" + text


def business_name(reminder: Reminder) -> str:
    """
    The name a customer should see on a chase message.

    The account's name, not the agent's. An agent is named by the owner for
    his own navigation — "Payment reminders", "Fees" — and Kumar receiving a
    message signed "Payment reminders" has no idea who is asking him for
    ₹4,500. He knows "Spice Garden", because that is who he buys from.

    Getting this wrong does not look like a bug. It looks like a scam, and it
    is answered by not paying and reporting the sender.
    """
    agent = getattr(reminder, "agent", None)
    if agent is None:
        return "your supplier"
    account = getattr(agent, "account", None)
    if account is not None and account.name:
        return account.name
    return agent.name


def chase_tone(occurrence: Occurrence) -> str:
    """
    The temperature for this step.

    Read from the occurrence, which carries what the chase policy decided when
    the invoice was raised. Falling back on the offset rather than defaulting
    to "firm" matters: an occurrence written before tones existed, or by a
    policy missing the field, must not suddenly start shouting at somebody.
    """
    if occurrence.tone:
        return occurrence.tone
    offset = occurrence.offset_days or 0
    if offset <= 0:
        return "friendly"
    if offset <= 3:
        return "neutral"
    return "firm"


def build_chase(
    *,
    reminder: Reminder,
    person: Person,
    occurrence: Occurrence,
    channel: str,
) -> Message:
    """
    What a chase step says, in writing.

    Reads the invoice off the reminder, so the amount, the due date and the
    payment link are the real ones rather than a copy made when the chase was
    written. An invoice part-paid yesterday asks for the balance today.
    """
    invoice = reminder.invoice
    business = business_name(reminder)
    tone = chase_tone(occurrence)
    what = invoice.description or f"invoice {invoice.number}"
    due = f"{invoice.due_on:%d %b}"
    days = max((occurrence.local_due_at.date() - invoice.due_on).days, 0)

    # Ask for what is actually left. Someone who has paid ₹2,000 of ₹4,500 and
    # is then asked for ₹4,500 again concludes the business has lost his money.
    outstanding = invoice.outstanding
    part_paid = float(invoice.paid_amount or 0) > 0

    lead = _CHASE_LEAD[tone].format(
        what=what, amount=format_rupees(outstanding), due=due, days=days
    )

    lines = [f"Hello {person.name},", "", lead]

    if part_paid:
        lines += [
            "",
            f"We have received {format_rupees(invoice.paid_amount)} of "
            f"{format_rupees(invoice.amount)}. This is the balance.",
        ]

    if invoice.payment_link_url:
        lines += ["", "You can pay here:", invoice.payment_link_url]

    if channel == "email":
        lines += [
            "",
            "Already paid? Use this link and we will stop the reminders while "
            "we check:",
            answer_url(occurrence.id, "done"),
        ]

    lines += [
        "",
        "---",
        f"{business} · invoice {invoice.number}",
        "Reply STOP to receive no further messages.",
    ]

    return Message(
        subject=_CHASE_SUBJECT[tone].format(
            business=business, what=what, due=due, days=days
        ),
        body="\n".join(lines),
    )


# The spoken opening for a chase call, per language and per tone. The plan's
# own walkthrough is the Tamil friendly line, kept close to as written there.
#
# Like every Indian-language string in this file, these need a native speaker
# to sign them off before the first real call. Money is a harder register than
# medicine: a sentence that is a shade too direct in Tamil is an insult, and an
# insulted customer does not pay faster.
_CHASE_SPOKEN = {
    "english": {
        "friendly": "Hello {name}, calling from {business}. Your {what} of {amount} is due on {due}.",
        "neutral": "Hello {name}, calling from {business}. Your {what} of {amount} was due on {due} and is still pending.",
        "firm": "Hello {name}, calling from {business}. Your {what} of {amount} is now {days} days overdue.",
    },
    "tamil": {
        "friendly": "வணக்கம் {name}, {business}-ல இருந்து. உங்க {what} {amount} {due} அன்னைக்கு கட்டணும்.",
        "neutral": "வணக்கம் {name}, {business}-ல இருந்து. உங்க {what} {amount} பாக்கி இருக்கு.",
        "firm": "வணக்கம் {name}, {business}-ல இருந்து. உங்க {what} {amount} {days} நாளா பாக்கி இருக்கு.",
    },
    "telugu": {
        "friendly": "నమస్కారం {name}, {business} నుంచి. మీ {what} {amount} {due} నాటికి కట్టాలి.",
        "neutral": "నమస్కారం {name}, {business} నుంచి. మీ {what} {amount} ఇంకా పెండింగ్‌లో ఉంది.",
        "firm": "నమస్కారం {name}, {business} నుంచి. మీ {what} {amount} {days} రోజులుగా పెండింగ్‌లో ఉంది.",
    },
    "kannada": {
        "friendly": "ನಮಸ್ಕಾರ {name}, {business} ಇಂದ. ನಿಮ್ಮ {what} {amount} {due} ರಂದು ಕಟ್ಟಬೇಕು.",
        "neutral": "ನಮಸ್ಕಾರ {name}, {business} ಇಂದ. ನಿಮ್ಮ {what} {amount} ಇನ್ನೂ ಬಾಕಿ ಇದೆ.",
        "firm": "ನಮಸ್ಕಾರ {name}, {business} ಇಂದ. ನಿಮ್ಮ {what} {amount} {days} ದಿನಗಳಿಂದ ಬಾಕಿ ಇದೆ.",
    },
    "malayalam": {
        "friendly": "നമസ്കാരം {name}, {business}-ൽ നിന്ന്. നിങ്ങളുടെ {what} {amount} {due}-ന് അടയ്ക്കണം.",
        "neutral": "നമസ്കാരം {name}, {business}-ൽ നിന്ന്. നിങ്ങളുടെ {what} {amount} ഇപ്പോഴും ബാക്കിയാണ്.",
        "firm": "നമസ്കാരം {name}, {business}-ൽ നിന്ന്. നിങ്ങളുടെ {what} {amount} {days} ദിവസമായി ബാക്കിയാണ്.",
    },
}


def build_chase_spoken_opening(
    *, reminder: Reminder, person: Person, occurrence: Occurrence
) -> str:
    """
    The first sentence of a chase call, spoken word for word.

    Never generated by the model, for the same reason the Nudge opening is
    not: this is what a customer hears from an unknown number, and it is the
    two seconds in which they decide whether this is their supplier or a scam.
    It says who is calling before it says anything about money.
    """
    invoice = reminder.invoice
    business = business_name(reminder)
    language = spoken_language(person.language)
    tone = chase_tone(occurrence)
    days = max((occurrence.local_due_at.date() - invoice.due_on).days, 0)

    table = _CHASE_SPOKEN.get(language, _CHASE_SPOKEN["english"])
    return table[tone].format(
        name=person.name,
        business=business,
        what=invoice.description or "bill",
        amount=format_rupees(invoice.outstanding),
        due=f"{invoice.due_on:%d %b}",
        days=days,
    )
