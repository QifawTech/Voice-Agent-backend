"""
Voice Agent Platform — WhatsApp Templates (Nudge phase 2)

The problem: WhatsApp will not let you write the message.

Every other channel writes its sentence at send time. WhatsApp does not. A
message the business starts can only use wording Meta approved in advance,
with numbered blanks ({{1}}, {{2}}) for the parts that change. So this module
is not a message builder. It is the list of sentences we ask Meta to approve,
and the code that fills their blanks.

Approval takes days to weeks and happens once per template per language.
Submitting the wrong wording costs another round. So every sentence here is
checked by `lint()` against Meta's rules before anyone submits it, and the
same definitions produce the submission JSON (`submission_payload`), so what
we submit and what we send cannot drift apart.

The set
-------
21 reusable templates, one per kind of reminder rather than one per use case.
A gas bill, a school fee and a credit card bill are all `payment_due`; what
changes is the title in the first blank. Which template a reminder uses is
decided by its intent and stage, in whatsapp_resolver.py, never here.

Two older templates are kept beside them:

    reminder_due   approved on the test account before this set existed.
                   Kept as a fallback for intents where "is due on" is true.
    invoice_due    Vasool's draft. Never submitted and not sendable yet.

Rules every sentence here keeps (all enforced by lint() and the tests)
---------------------------------------------------------------------
- Utility only: no offers, no persuasion, no "renew today", no "free".
- Never claims something is unpaid, undelivered or not done.
- Cancellation never promises "no charge": we do not know the terms.
- A blank is never the first or last thing in the body, and two blanks are
  never side by side. Meta rejects both.
- Each body ends with a fixed sentence saying what the button does.
- Dates are the event's date (the expiry, the due date, the appointment),
  never the day the warning happens to be sent.

What a blank can hold
---------------------
    title    the reminder's title, as typed ("electricity bill")
    date     the event date, "5 Jan 2027"
    time     the event's clock time, "16:00"
    amount   "₹2,350", only in the two amount templates
    reason   only in renewal_due and expiry_warning: why this reminder came,
             which matters most for a warning sent months early

The reason is optional for the user but never empty in a message: Meta
cannot send a blank blank. It comes from the user's own words, else the
preset's default, else the intent's (reminder_presets.resolve_reason).
Instructions are not a blank anywhere: they go in the email and the call.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date

from app.models.occurrence import Occurrence
from app.models.person import Person
from app.models.reminder import Reminder

# Meta approves a template per language, and names the languages its own way.
# Our `people.language` holds the voice pipeline's names ("tamil"), so the two
# have to be mapped. A language with no entry falls back to English: a
# reminder in the wrong language still reminds, and silence does not.
_META_LANGUAGE = {
    "english": "en",
    "en": "en",
    "tamil": "ta",
    "ta": "ta",
    "telugu": "te",
    "te": "te",
    "kannada": "kn",
    "kn": "kn",
    "malayalam": "ml",
    "ml": "ml",
}

# Languages we have written wording for. English first, then Tamil; the other
# three come later (the user's order of priority, 10 Dec 2026).
PREPARED_LANGUAGES = ("en", "ta")

LANGUAGE_NAMES = {"en": "English", "ta": "Tamil", "te": "Telugu", "kn": "Kannada", "ml": "Malayalam"}

PARAM_KEYS = ("title", "date", "time", "amount", "reason")


def meta_language(language: str | None) -> str:
    """The language code Meta knows this person's language by."""
    return _META_LANGUAGE.get((language or "").strip().lower(), "en")


@dataclass(frozen=True)
class TemplateButton:
    """One quick-reply button: its English label and what a tap means."""

    label: str
    action: str  # "done" | "snooze" | "paid" | "said_paid" | "stop"


@dataclass(frozen=True)
class TemplateText:
    """
    One language's wording of a template.

    `params` says which value goes in {{1}}, {{2}}... Each language has its
    own order, because Tamil puts the date in a different place from English
    and Meta wants the blanks numbered in the order they appear.
    `buttons` are the quick-reply labels, in the same order as the
    template's actions.
    """

    body: str
    params: tuple[str, ...]
    buttons: tuple[str, ...] = ()


@dataclass(frozen=True)
class TemplateSpec:
    """One template: what it is for, its wording per language, its buttons."""

    name: str
    intents: tuple[str, ...]
    # Which stages it can speak for truthfully. "It is time to take" is wrong
    # two days early; "was due on" is wrong before the date.
    stages: tuple[str, ...]
    # One action per button, the same in every language.
    actions: tuple[str, ...]
    texts: dict[str, TemplateText]
    # Example title per language, submitted with the template: Meta requires
    # a sample value for every blank.
    example_title: dict[str, str] = field(default_factory=dict)
    category: str = "UTILITY"
    # Part of the 21 we prepare and submit. False for the two older ones.
    submit: bool = True
    # False only for invoice_due: drafted for Vasool, not fillable yet.
    sendable: bool = True

    # Kept for the code and tests written before languages existed.
    @property
    def body(self) -> str:
        return self.texts["en"].body

    @property
    def slots(self) -> int:
        return len(self.texts["en"].params)

    @property
    def buttons(self) -> tuple[TemplateButton, ...]:
        labels = self.texts["en"].buttons
        return tuple(TemplateButton(l, a) for l, a in zip(labels, self.actions))

    @property
    def sendable_today(self) -> bool:
        return self.sendable

    def needs(self, language: str) -> tuple[str, ...]:
        text = self.texts.get(language)
        return text.params if text else ()


_DONE_LATER = ("done", "snooze")
_ACK = ("done",)
_LATER_TA = "பிறகு நினைவூட்டு"
_TAP_TA = "கீழே உள்ள பொத்தானைத் தட்டவும்."
_AHEAD = ("advance", "due")


def _spec(name, intents, stages, actions, en, ta, examples, **kw) -> TemplateSpec:
    return TemplateSpec(
        name=name,
        intents=intents,
        stages=stages,
        actions=actions,
        texts={"en": en, "ta": ta} if ta else {"en": en},
        example_title=examples,
        **kw,
    )


_SPECS: list[TemplateSpec] = [
    _spec(
        "medicine_reminder", ("take",), ("due",), _DONE_LATER,
        TemplateText(
            "It is time to take your {{1}}. Please tap Taken after you take it.",
            ("title",), ("Taken", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} எடுத்துக்கொள்ளும் நேரம் இது. எடுத்துக்கொண்ட பிறகு " + _TAP_TA,
            ("title",), ("எடுத்துக்கொண்டேன்", _LATER_TA),
        ),
        {"en": "BP tablet", "ta": "BP மாத்திரை"},
    ),
    _spec(
        "task_reminder", ("do",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Your task {{1}} is scheduled for {{2}} at {{3}}. Please tap Done once it is finished.",
            ("title", "date", "time"), ("Done", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் பணி: {{1}}. திட்டமிட்ட தேதி {{2}}, நேரம் {{3}}. முடிந்ததும் " + _TAP_TA,
            ("title", "date", "time"), ("முடிந்தது", _LATER_TA),
        ),
        {"en": "water the plants", "ta": "செடிகளுக்கு தண்ணீர் ஊற்றுதல்"},
    ),
    _spec(
        "custom_reminder", ("custom",), _AHEAD, _DONE_LATER,
        TemplateText(
            "As you asked, this is your reminder about {{1}} on {{2}} at {{3}}. "
            "Please tap Done once it is taken care of.",
            ("title", "date", "time"), ("Done", "Remind me later"),
        ),
        TemplateText(
            "நீங்கள் கேட்டபடி, {{1}} பற்றிய நினைவூட்டல் இது. தேதி {{2}}, நேரம் {{3}}. முடிந்ததும் " + _TAP_TA,
            ("title", "date", "time"), ("முடிந்தது", _LATER_TA),
        ),
        {"en": "call the bank", "ta": "வங்கியை அழைத்தல்"},
    ),
    # The amount version is listed first: the resolver takes the first one
    # whose blanks it can fill, so a reminder with an amount says it.
    _spec(
        "payment_amount_due", ("pay",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Your {{1}} payment of {{2}} is due on {{3}}. If you have already paid, please tap Paid.",
            ("title", "amount", "date"), ("Paid", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} தொகை {{2}}. இதைச் செலுத்த வேண்டிய தேதி {{3}}. "
            "ஏற்கனவே செலுத்தியிருந்தால் " + _TAP_TA,
            ("title", "amount", "date"), ("செலுத்திவிட்டேன்", _LATER_TA),
        ),
        {"en": "electricity bill", "ta": "மின்சாரக் கட்டணம்"},
    ),
    _spec(
        "payment_due", ("pay",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Your {{1}} payment is due on {{2}}. If you have already paid, please tap Paid.",
            ("title", "date"), ("Paid", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} செலுத்த வேண்டிய தேதி {{2}}. ஏற்கனவே செலுத்தியிருந்தால் " + _TAP_TA,
            ("title", "date"), ("செலுத்திவிட்டேன்", _LATER_TA),
        ),
        {"en": "electricity bill", "ta": "மின்சாரக் கட்டணம்"},
    ),
    _spec(
        "auto_debit_amount_due", ("auto_debit",), _AHEAD, _ACK,
        TemplateText(
            "Your {{1}} of {{2}} is set to be auto-debited on {{3}}. Please keep enough balance in your account.",
            ("title", "amount", "date"), ("Got it",),
        ),
        TemplateText(
            "உங்கள் {{1}} க்கான {{2}} தொகை {{3}} அன்று உங்கள் கணக்கிலிருந்து தானாகப் பிடித்தம் "
            "செய்யப்படும். போதுமான இருப்பு வைத்திருக்கவும்.",
            ("title", "amount", "date"), ("சரி",),
        ),
        {"en": "home loan EMI", "ta": "வீட்டுக் கடன் EMI"},
    ),
    _spec(
        "auto_debit_due", ("auto_debit",), _AHEAD, _ACK,
        TemplateText(
            "Your {{1}} is set to be auto-debited on {{2}}. Please keep enough balance in your account.",
            ("title", "date"), ("Got it",),
        ),
        TemplateText(
            "உங்கள் {{1}} தொகை {{2}} அன்று உங்கள் கணக்கிலிருந்து தானாகப் பிடித்தம் செய்யப்படும். "
            "போதுமான இருப்பு வைத்திருக்கவும்.",
            ("title", "date"), ("சரி",),
        ),
        {"en": "home loan EMI", "ta": "வீட்டுக் கடன் EMI"},
    ),
    # One template for every follow-up after the date, whatever the intent.
    # Conditional on purpose: no reply does not mean not done.
    _spec(
        "overdue_reminder",
        ("do", "custom", "pay", "renew", "submit", "health_check", "service", "refill", "follow_up"),
        ("overdue",), _DONE_LATER,
        TemplateText(
            "This is a follow-up about your {{1}}, which was due on {{2}}. "
            "If it is already done, please tap Done.",
            ("title", "date"), ("Done", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} பற்றிய தொடர் நினைவூட்டல் இது. இதன் தேதி {{2}}. "
            "ஏற்கனவே முடிந்திருந்தால் " + _TAP_TA,
            ("title", "date"), ("முடிந்தது", _LATER_TA),
        ),
        {"en": "electricity bill", "ta": "மின்சாரக் கட்டணம்"},
    ),
    _spec(
        "renewal_due", ("renew",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Your {{1}} is due for renewal on {{2}}. Reason for this reminder: {{3}}. "
            "Please tap Renewed once it is done.",
            ("title", "date", "reason"), ("Renewed", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} புதுப்பிக்க வேண்டிய தேதி {{2}}. இந்த நினைவூட்டலுக்கான காரணம்: {{3}}. "
            "புதுப்பித்ததும் " + _TAP_TA,
            ("title", "date", "reason"), ("புதுப்பித்துவிட்டேன்", _LATER_TA),
        ),
        {"en": "car insurance", "ta": "கார் காப்பீடு"},
    ),
    _spec(
        "expiry_warning", ("expire",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Your {{1}} expires on {{2}}. Reason for this reminder: {{3}}. "
            "Please tap Got it to confirm you have seen this.",
            ("title", "date", "reason"), ("Got it", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} காலாவதியாகும் தேதி {{2}}. இந்த நினைவூட்டலுக்கான காரணம்: {{3}}. "
            "இதைப் பார்த்ததை உறுதிப்படுத்த " + _TAP_TA,
            ("title", "date", "reason"), ("சரி", _LATER_TA),
        ),
        {"en": "passport", "ta": "பாஸ்போர்ட்"},
    ),
    _spec(
        "cancellation_deadline", ("cancel",), _AHEAD, _DONE_LATER,
        TemplateText(
            "The last day to cancel your {{1}} is {{2}}. Please check its terms for any charges. "
            "Tap Done once you have decided.",
            ("title", "date"), ("Done", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} ரத்து செய்ய கடைசி நாள் {{2}}. கட்டணம் ஏதேனும் உண்டா என அதன் "
            "விதிமுறைகளைப் பார்க்கவும். முடிவு செய்ததும் " + _TAP_TA,
            ("title", "date"), ("முடிந்தது", _LATER_TA),
        ),
        {"en": "streaming subscription", "ta": "ஸ்ட்ரீமிங் சந்தா"},
    ),
    _spec(
        "deadline_due", ("submit",), _AHEAD, _DONE_LATER,
        TemplateText(
            "The deadline for your {{1}} is {{2}}. Please tap Done once it is submitted.",
            ("title", "date"), ("Done", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} சமர்ப்பிக்க கடைசி நாள் {{2}}. சமர்ப்பித்ததும் " + _TAP_TA,
            ("title", "date"), ("முடிந்தது", _LATER_TA),
        ),
        {"en": "income tax return", "ta": "வருமான வரி தாக்கல்"},
    ),
    _spec(
        "appointment_due", ("attend",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Your {{1}} is on {{2}} at {{3}}. Please tap Got it once you have noted it.",
            ("title", "date", "time"), ("Got it", "Remind me later"),
        ),
        TemplateText(
            "நினைவூட்டல்: உங்கள் {{1}}, தேதி {{2}}, நேரம் {{3}}. குறித்துக்கொண்டதும் " + _TAP_TA,
            ("title", "date", "time"), ("சரி", _LATER_TA),
        ),
        {"en": "dentist appointment", "ta": "பல் மருத்துவர் சந்திப்பு"},
    ),
    _spec(
        "departure_due", ("depart",), _AHEAD, _ACK,
        TemplateText(
            "Your {{1}} departs on {{2}} at {{3}}. Please plan to reach on time.",
            ("title", "date", "time"), ("Got it",),
        ),
        TemplateText(
            "உங்கள் {{1}} புறப்படும் தேதி {{2}}, நேரம் {{3}}. நேரத்திற்கு முன்பே சென்றடையத் திட்டமிடவும்.",
            ("title", "date", "time"), ("சரி",),
        ),
        {"en": "flight to Delhi", "ta": "டெல்லி விமானம்"},
    ),
    _spec(
        "health_due", ("health_check",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Health reminder: your {{1}} is due on {{2}}. Please tap Done once it is done or booked.",
            ("title", "date"), ("Done", "Remind me later"),
        ),
        TemplateText(
            "உடல்நல நினைவூட்டல்: உங்கள் {{1}} செய்ய வேண்டிய தேதி {{2}}. "
            "முடிந்ததும் அல்லது முன்பதிவு செய்ததும் " + _TAP_TA,
            ("title", "date"), ("முடிந்தது", _LATER_TA),
        ),
        {"en": "blood sugar test", "ta": "இரத்த சர்க்கரை பரிசோதனை"},
    ),
    _spec(
        "service_due", ("service",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Maintenance reminder: your {{1}} is due on {{2}}. Please tap Done once it is completed.",
            ("title", "date"), ("Done", "Remind me later"),
        ),
        TemplateText(
            "பராமரிப்பு நினைவூட்டல்: உங்கள் {{1}} செய்ய வேண்டிய தேதி {{2}}. முடிந்ததும் " + _TAP_TA,
            ("title", "date"), ("முடிந்தது", _LATER_TA),
        ),
        {"en": "car service", "ta": "கார் சர்வீஸ்"},
    ),
    _spec(
        "refill_due", ("refill",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Your {{1}} needs a refill by {{2}}. Please tap Refilled once you have it.",
            ("title", "date"), ("Refilled", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} மீண்டும் வாங்க வேண்டும். கடைசி தேதி {{2}}. வாங்கியதும் " + _TAP_TA,
            ("title", "date"), ("வாங்கிவிட்டேன்", _LATER_TA),
        ),
        {"en": "gas cylinder", "ta": "சமையல் எரிவாயு சிலிண்டர்"},
    ),
    # Information only: nothing to do, so nothing to tap.
    _spec(
        "occasion_due", ("celebrate",), _AHEAD, (),
        TemplateText(
            "This is a reminder that {{1}} is on {{2}}. No reply is needed.",
            ("title", "date"),
        ),
        TemplateText(
            "நினைவூட்டல்: {{1}} வரும் தேதி {{2}}. பதில் அனுப்பத் தேவையில்லை.",
            ("title", "date"),
        ),
        {"en": "Amma's birthday", "ta": "அம்மாவின் பிறந்தநாள்"},
    ),
    _spec(
        "maturity_due", ("mature",), _AHEAD, _ACK,
        TemplateText(
            "Your {{1}} matures on {{2}}. Please tap Got it once you have seen this.",
            ("title", "date"), ("Got it",),
        ),
        TemplateText(
            "உங்கள் {{1}} முதிர்வடையும் தேதி {{2}}. பார்த்ததும் " + _TAP_TA,
            ("title", "date"), ("சரி",),
        ),
        {"en": "fixed deposit", "ta": "நிலை வைப்பு"},
    ),
    _spec(
        "delivery_expected", ("deliver",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Your {{1}} is expected to arrive on {{2}}. Please tap Received once it arrives.",
            ("title", "date"), ("Received", "Not yet"),
        ),
        TemplateText(
            "உங்கள் {{1}} வந்து சேரும் என எதிர்பார்க்கப்படும் தேதி {{2}}. கிடைத்ததும் " + _TAP_TA,
            ("title", "date"), ("கிடைத்தது", "இன்னும் இல்லை"),
        ),
        {"en": "parcel", "ta": "பார்சல்"},
    ),
    _spec(
        "followup_due", ("follow_up",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Please follow up on your {{1}} by {{2}}. Tap Done once you have followed up.",
            ("title", "date"), ("Done", "Remind me later"),
        ),
        TemplateText(
            "உங்கள் {{1}} குறித்து பின்தொடர வேண்டும். கடைசி தேதி {{2}}. பின்தொடர்ந்ததும் " + _TAP_TA,
            ("title", "date"), ("முடிந்தது", _LATER_TA),
        ),
        {"en": "refund request", "ta": "பணம் திரும்பப் பெறும் கோரிக்கை"},
    ),
    # ---- the two older templates, outside the 21 ----
    # Approved (en) on the test account on 26 Nov 2026, worded exactly as
    # approved. The fallback for intents where "is due on" is true.
    _spec(
        "reminder_due",
        ("collect",), _AHEAD, _DONE_LATER,
        TemplateText(
            "Your {{1}} is due on {{2}}. Please tap below once done.",
            ("title", "date"), ("Done", "Remind me later"),
        ),
        None,
        {"en": "electricity bill"},
        submit=False,
    ),
    # The medicine template already approved on the test account, worded as
    # Meta holds it. Meta filed it as MARKETING, and a name cannot be reused,
    # so the new wording is submitted as medicine_reminder. Until that is
    # approved, this one still carries medicine reminders. Not resubmitted.
    _spec(
        "medicine_due",
        ("take",), ("due",), _DONE_LATER,
        TemplateText(
            "Time for your {{1}}. Please tap below once taken.",
            ("title",), ("Taken", "Snooze 1 hour"),
        ),
        None,
        {"en": "BP tablet"},
        submit=False,
    ),
    # Vasool's draft, unchanged. Not submitted and not sendable: it needs the
    # customer's and the business's names, which a chase does not carry yet.
    _spec(
        "invoice_due", (), _AHEAD, ("paid", "said_paid"),
        TemplateText(
            "Hi {{1}}, your {{2}} bill from {{3}} is ₹{{4}}, due {{5}}.",
            ("customer", "title", "business", "amount", "date"), ("Pay now", "Already paid"),
        ),
        None,
        {"en": "October fees"},
        submit=False,
        sendable=False,
    ),
]

TEMPLATES: dict[str, TemplateSpec] = {s.name: s for s in _SPECS}

# The 21 we prepare and submit.
SUBMISSION_SET: tuple[str, ...] = tuple(s.name for s in _SPECS if s.submit)


# What Meta actually has, for an account that has never been synced
# (whatsapp_approvals.py). These are the two templates approved on the test
# account before syncing existed, worded as Meta holds them, read on 10 Dec
# 2026. Without this, every WhatsApp reminder would stop the day this code
# ships, until someone runs a sync. Replaced by real data at the first sync.
@dataclass(frozen=True)
class LiveTemplate:
    """A template as Meta holds it for one account and language."""

    name: str
    language: str
    status: str
    category: str
    body: str
    buttons: tuple[str, ...] = ()


KNOWN_BEFORE_SYNC: tuple[LiveTemplate, ...] = (
    LiveTemplate(
        "reminder_due", "en", "APPROVED", "UTILITY",
        "Your {{1}} is due on {{2}}. Please tap below once done.",
        ("Done", "Remind me later"),
    ),
    LiveTemplate(
        "medicine_due", "en", "APPROVED", "MARKETING",
        "Time for your {{1}}. Please tap below once taken.",
        ("Taken", "Snooze 1 hour"),
    ),
)


# --------------------------------------------------------------- the message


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
    # The wording the person will actually read: Meta's approved body when we
    # have it, otherwise ours. And the button labels beside it.
    body: str = ""
    buttons: tuple[str, ...] = ()
    category: str = "UTILITY"

    def preview(self) -> str:
        """The message exactly as the person will read it."""
        text = self.body or TEMPLATES[self.name].texts.get(
            self.language, TEMPLATES[self.name].texts["en"]
        ).body
        return fill(text, self.params)


def fill(body: str, values) -> str:
    """Put values into {{1}}, {{2}}... in one pass, so a value holding '{{2}}' stays as typed."""
    values = tuple(values)

    def swap(match: re.Match) -> str:
        index = int(match.group(1)) - 1
        return values[index] if 0 <= index < len(values) else match.group(0)

    return re.sub(r"\{\{(\d+)\}\}", swap, body)


def button_payload(action: str, occurrence_id) -> str:
    """
    What one tap sends back.

    The occurrence id travels in the payload because a reply is not
    necessarily about the newest reminder. Someone may answer at 23:00 a
    message sent at 21:00, by which time another reminder has gone out.
    Without the id the server would have to guess, and guessing wrong marks
    the wrong tablet as taken.

    Meta caps a quick-reply payload at 128 characters; this is at most 46.
    """
    return f"{action}:{occurrence_id}"


def parse_payload(payload: str) -> tuple[str, str] | None:
    """
    Read a payload back. Returns (action, occurrence_id), or None if malformed.

    Never raises: this parses a string that arrived over the internet.
    """
    if not payload or ":" not in payload:
        return None
    action, _, occurrence_id = payload.partition(":")
    if not action or not occurrence_id:
        return None
    return action, occurrence_id


# ----------------------------------------------------------------- the dates


def actual_due_date(reminder: Reminder, occurrence: Occurrence) -> date:
    """
    The date the thing is really about, which is not always the day we send.

    A passport expiring 12 Mar 2027 sends its first warning on 15 Jun 2026.
    That warning must name 12 Mar 2027. A bill due on the 5th warned on the
    3rd must name the 5th. A follow-up on the 8th must name the 5th too.

        Vasool chase     the invoice's due date (it can be edited later)
        any new moment   its anchor_date, the date it is about
        older expiry     the reminder's due_date
        anything else    the day it fires, moved by the lead time, so a
                         00:30 appointment warned at 23:30 names the next day
    """
    invoice = getattr(reminder, "invoice", None)
    if invoice is not None and getattr(invoice, "due_on", None) is not None:
        return invoice.due_on
    anchor = getattr(occurrence, "anchor_date", None)
    if anchor is not None:
        return anchor
    if reminder.schedule_kind == "expiry" and reminder.due_date is not None:
        return reminder.due_date
    from datetime import timedelta

    lead = timedelta(minutes=int(getattr(reminder, "lead_minutes", 0) or 0))
    return (occurrence.local_due_at + lead).date()


event_date = actual_due_date


def _format_date(moment: date) -> str:
    """
    "20 Nov 2026", the same in every language.

    Template blanks are plain text, so a Tamil month name would have to be
    built here, and a half-translated date reads worse than one everybody can
    parse. The sentence around it is already in their language.
    """
    return f"{moment.day} {moment:%b} {moment.year}"


def clean_value(value: str, limit: int = 100) -> str:
    """
    A blank's value as Meta will accept it.

    Meta refuses a parameter holding a new line, a tab or more than four
    spaces in a row (error 132018), and the whole message fails. A title
    typed with a stray line break should not cost Amma her reminder.
    """
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def build_template(
    *,
    person: Person,
    reminder: Reminder,
    occurrence: Occurrence,
    book=None,
    allow_marketing: bool = False,
) -> TemplateMessage:
    """
    The template this reminder would send, filled. Kept for older callers.

    Goes through the resolver, the same as delivery. Without a `book` of
    approvals it uses what Meta held before syncing existed.
    """
    from app.services.whatsapp_resolver import resolve_template

    resolution = resolve_template(
        person=person, reminder=reminder, occurrence=occurrence, book=book,
        allow_marketing=allow_marketing,
    )
    if resolution.message is None:
        raise LookupError(resolution.reason)
    return resolution.message


def action_for(template_name: str, button_index: int) -> str | None:
    """Which action a given button on a given template means."""
    spec = TEMPLATES.get(template_name)
    if spec is None or button_index >= len(spec.actions):
        return None
    return spec.actions[button_index]


# ------------------------------------------------------------- policy checks

_PLACEHOLDER = re.compile(r"\{\{(\d+)\}\}")
_NAME = re.compile(r"^[a-z0-9_]{1,512}$")
# Words that make a reminder read as marketing, or promise what we do not
# know. Checked against every language's wording in lowercase.
_BANNED = (
    "offer", "discount", "save ", "buy ", "free", "deal", "sale", "limited time",
    "hurry", "cashback", "upgrade", "renew today", "don't miss", "exclusive",
    "without charge", "no charge", "http", "www.",
    "இலவச", "தள்ளுபடி", "சலுகை",
)
BANNED_WORDS = _BANNED
MAX_BODY = 1024
MAX_BUTTON_LABEL = 25


def _has_letter(text: str) -> bool:
    return any(unicodedata.category(ch).startswith("L") for ch in text)


def _label_ok(label: str) -> bool:
    # Letters (Tamil vowel signs are marks), digits and spaces only.
    return all(
        unicodedata.category(ch)[0] in ("L", "M", "N") or ch == " " for ch in label
    )


def lint(spec: TemplateSpec, language: str) -> list[str]:
    """
    Every reason Meta's review or send API would refuse this wording.

    Meta's own pages state the length, button and naming limits and the
    utility rules. The blank-placement rules (not first, not last, never two
    side by side, not too many for the length) are from Meta's rejection
    reasons in practice; they are not on the pages we read, so they are
    applied as the safe side of the line.
    """
    problems: list[str] = []
    text = spec.texts.get(language)
    if text is None:
        return [f"no {LANGUAGE_NAMES.get(language, language)} wording"]

    if not _NAME.match(spec.name):
        problems.append("name must be lowercase letters, digits and underscores")
    body = text.body
    if len(body) > MAX_BODY:
        problems.append(f"body is {len(body)} characters; Meta allows {MAX_BODY}")

    numbers = [int(n) for n in _PLACEHOLDER.findall(body)]
    if numbers != list(range(1, len(numbers) + 1)):
        problems.append(f"blanks must be numbered 1, 2, 3 in order; found {numbers}")
    if len(numbers) != len(text.params):
        problems.append(f"{len(numbers)} blanks but {len(text.params)} values")
    unknown = [p for p in text.params if p not in PARAM_KEYS + ("customer", "business")]
    if unknown:
        problems.append(f"unknown values {unknown}")

    pieces = _PLACEHOLDER.split(body)
    fixed = pieces[0::2]  # the text around and between the blanks
    if numbers:
        if not _has_letter(fixed[0]):
            problems.append("body starts with a blank")
        if not _has_letter(fixed[-1]):
            problems.append("body ends with a blank")
        if any(not _has_letter(between) for between in fixed[1:-1]):
            problems.append("two blanks are side by side")
        fixed_chars = sum(len(f.strip()) for f in fixed)
        if fixed_chars < 15 * len(numbers):
            problems.append("too many blanks for the amount of fixed text")
        # Meta's create API: "no more than about one placeholder for every
        # three words" (error 2388293, parameters words ratio).
        words = len(" ".join(fixed).split())
        if words < 3 * len(numbers):
            problems.append(f"{len(numbers)} blanks for {words} words; Meta wants 3 words per blank")

    lower = body.casefold()
    for word in _BANNED:
        if word in lower:
            problems.append(f"contains '{word.strip()}', which reads as marketing or promises terms")

    if len(text.buttons) != len(spec.actions):
        problems.append(f"{len(text.buttons)} button labels for {len(spec.actions)} actions")
    for label in text.buttons:
        if len(label) > MAX_BUTTON_LABEL:
            problems.append(f"button '{label}' is over {MAX_BUTTON_LABEL} characters")
        if not _label_ok(label):
            problems.append(f"button '{label}' has characters other than letters and digits")
    if any(_is_emoji(ch) for ch in body):
        problems.append("body contains an emoji")
    return problems


def _is_emoji(ch: str) -> bool:
    return unicodedata.category(ch) == "So"


# Sample values Meta needs for each blank at submission.
_EXAMPLES = {"date": "5 Jan 2027", "time": "09:00", "amount": "₹2,350"}
_EXAMPLE_REASON = {
    "en": "To plan the renewal before it expires",
    "ta": "காலாவதியாகும் முன் புதுப்பிக்கத் திட்டமிடுவதற்காக",
}


_EXAMPLE_REASON_EXPIRY = {
    "en": "To renew it before it expires",
    "ta": "காலாவதியாகும் முன் புதுப்பிப்பதற்காக",
}


def example_values(spec: TemplateSpec, language: str) -> list[str]:
    text = spec.texts[language]
    title = spec.example_title.get(language) or spec.example_title.get("en", "reminder")
    reasons = _EXAMPLE_REASON_EXPIRY if spec.name == "expiry_warning" else _EXAMPLE_REASON
    values = {"title": title, "reason": reasons.get(language, reasons["en"])}
    return [values.get(key) or _EXAMPLES.get(key, key) for key in text.params]


def submission_payload(spec: TemplateSpec, language: str) -> dict:
    """
    The JSON Meta's create-template API takes, for review only.

    Nothing in this codebase posts it. Submitting is a separate, deliberate
    step that needs the owner's approval.
    """
    text = spec.texts[language]
    components: list[dict] = [
        {
            "type": "BODY",
            "text": text.body,
            "example": {"body_text": [example_values(spec, language)]},
        }
    ]
    if text.buttons:
        components.append(
            {
                "type": "BUTTONS",
                "buttons": [{"type": "QUICK_REPLY", "text": label} for label in text.buttons],
            }
        )
    return {
        "name": spec.name,
        "language": language,
        "category": spec.category,
        "parameter_format": "POSITIONAL",
        "components": components,
    }


def submission_batch(languages=PREPARED_LANGUAGES) -> list[dict]:
    """The 21 templates in each prepared language: 42 payloads."""
    return [
        submission_payload(TEMPLATES[name], lang)
        for lang in languages
        for name in SUBMISSION_SET
        if lang in TEMPLATES[name].texts
    ]


# Words that mean "stop messaging me", in the five languages the platform
# speaks plus the ones Meta's own clients suggest. Matched against the whole
# message, not as a substring: "I will stop by the chemist" is not an opt-out,
# and treating it as one silently ends every reminder that person has.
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
