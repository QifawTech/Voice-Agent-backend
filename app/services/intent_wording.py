"""
Voice Agent Platform — Wording by intent and stage (email and call)

The problem
-----------
Once a reminder can warn ahead and follow up afterwards, the old wording lies.
The old code read any number of days as "expires in N days", so a gas bill
warned two days early said "Your gas bill expires in 2 days". And a follow-up
after the date has to admit what we do not know: no reply does not mean not
done, so it may never say "you have not paid".

What this does
--------------
One sentence per intent, with the timing slotted in:

    due        "Your electricity bill payment is due today."
    advance    "Your electricity bill payment is due in 2 days, on 5 Dec 2026."
    overdue    "Your electricity bill was due on 5 Dec 2026. If it is already
                done, tap Done and we will stop reminding you."

Only used for reminders that have an intent of their own. Reminders made
before intents existed keep their old wording exactly (message_builder's
legacy path), so nothing a person already receives changes under them.

Rules this file keeps
---------------------
- Never claims something is unpaid, undelivered or not done. Overdue wording
  is conditional.
- Cancellation never promises "free" or "without charge": we do not know the
  terms.
- Medicine instructions are shown exactly as the user wrote them.
- WhatsApp wording is NOT here. WhatsApp can only send Meta-approved
  templates (whatsapp_templates.py); this is email and the call opening.
- English and Tamil are written here. Telugu, Kannada and Malayalam fall
  back to English email and the generic call opening, as before.
"""

from datetime import date, time, timedelta
from decimal import Decimal

# {title}, {when} ("today" / "tomorrow, 5 Dec 2026" / "in 3 days, on 5 Dec
# 2026"), {at} (the event's clock time). Written so {when} reads naturally in
# every one of them, and kept close to the WhatsApp templates so the same
# reminder says the same thing on every channel.
_LEAD: dict[str, str] = {
    "take": "It is time to take your {title}.",
    "do": "Reminder: {title}, {when} at {at}.",
    "custom": "Reminder: {title}, {when} at {at}.",
    "pay": "Your {title} payment is due {when}.",
    "auto_debit": "Your {title} is set to be auto-debited {when}. Please keep enough balance in your account.",
    "renew": "Your {title} is due for renewal {when}.",
    "expire": "Your {title} expires {when}.",
    "cancel": "The last day to cancel your {title} is {when}. Please check its terms for any charges.",
    "submit": "The deadline for your {title} is {when}.",
    "attend": "Your {title} is {when} at {at}.",
    "depart": "Your {title} departs {when} at {at}. Please plan to reach on time.",
    "health_check": "Your {title} is due {when}.",
    "service": "Your {title} is due {when}.",
    "refill": "Your {title} needs a refill {when}.",
    "celebrate": "This is a reminder that {title} is {when}.",
    "mature": "Your {title} matures {when}.",
    "deliver": "Your {title} is expected to arrive {when}.",
    "follow_up": "Please follow up on your {title} {when}.",
}

# The same sentences in written Tamil, for email. {when} is "இன்று",
# "நாளை (5 Dec 2026)" or "இன்னும் 3 நாட்களில் (5 Dec 2026)".
_LEAD_TA: dict[str, str] = {
    "take": "உங்கள் {title} எடுத்துக்கொள்ளும் நேரம் இது.",
    "do": "நினைவூட்டல்: {title}, {when} {at} மணிக்கு.",
    "custom": "நினைவூட்டல்: {title}, {when} {at} மணிக்கு.",
    "pay": "உங்கள் {title} செலுத்த வேண்டிய நாள்: {when}.",
    "auto_debit": "உங்கள் {title} {when} உங்கள் கணக்கிலிருந்து தானாகப் பிடித்தம் செய்யப்படும். போதுமான இருப்பு வைத்திருக்கவும்.",
    "renew": "உங்கள் {title} புதுப்பிக்க வேண்டிய நாள்: {when}.",
    "expire": "உங்கள் {title} காலாவதியாகும் நாள்: {when}.",
    "cancel": "உங்கள் {title} ரத்து செய்ய கடைசி நாள்: {when}. கட்டணம் ஏதேனும் உண்டா என அதன் விதிமுறைகளைப் பார்க்கவும்.",
    "submit": "உங்கள் {title} சமர்ப்பிக்க கடைசி நாள்: {when}.",
    "attend": "உங்கள் {title}: {when}, {at} மணிக்கு.",
    "depart": "உங்கள் {title} புறப்படுவது {when}, {at} மணிக்கு. நேரத்திற்கு முன்பே சென்றடையத் திட்டமிடவும்.",
    "health_check": "உங்கள் {title} செய்ய வேண்டிய நாள்: {when}.",
    "service": "உங்கள் {title} செய்ய வேண்டிய நாள்: {when}.",
    "refill": "உங்கள் {title} மீண்டும் வாங்க வேண்டிய நாள்: {when}.",
    "celebrate": "நினைவூட்டல்: {title}, {when}.",
    "mature": "உங்கள் {title} முதிர்வடையும் நாள்: {when}.",
    "deliver": "உங்கள் {title} வந்து சேரும் என எதிர்பார்க்கப்படும் நாள்: {when}.",
    "follow_up": "உங்கள் {title} குறித்து பின்தொடர வேண்டிய நாள்: {when}.",
}

# Spoken Tamil for the call opening: the everyday register the existing
# openings use ("எடுக்கற நேரம்"), not the written one. {when} is
# "இன்னைக்கு", "நாளைக்கு" or "இன்னும் 3 நாள்ல"; the full date is in the
# call's facts, so the agent can give it when asked.
_SPOKEN_TA: dict[str, str] = {
    "take": "{name}, {title} எடுக்கற நேரம்.",
    "do": "{name}, {when} {title} பத்தி ஒரு நினைவூட்டல்.",
    "custom": "{name}, {when} {title} பத்தி ஒரு நினைவூட்டல்.",
    "pay": "{name}, {title} {when} கட்டணும்.",
    "auto_debit": "{name}, {title} {when} அக்கவுண்ட்ல இருந்து தானா எடுத்துக்குவாங்க. போதுமான பணம் வச்சுக்கோங்க.",
    "renew": "{name}, உங்க {title} {when} புதுப்பிக்கணும்.",
    "expire": "{name}, உங்க {title} {when} காலாவதியாகுது.",
    "cancel": "{name}, {title} கேன்சல் பண்ண கடைசி நாள் {when}.",
    "submit": "{name}, {title} சமர்ப்பிக்க கடைசி நாள் {when}.",
    "attend": "{name}, உங்க {title} {when} {at} மணிக்கு.",
    "depart": "{name}, உங்க {title} {when} {at} மணிக்கு கிளம்புது.",
    "health_check": "{name}, {title} {when} பண்ணணும்.",
    "service": "{name}, {title} {when} பண்ணணும்.",
    "refill": "{name}, {title} {when} வாங்கணும்.",
    "celebrate": "{name}, {when} {title}.",
    "mature": "{name}, உங்க {title} {when} முதிர்வடையுது.",
    "deliver": "{name}, உங்க {title} {when} வரும்னு எதிர்பார்க்கப்படுது.",
    "follow_up": "{name}, {title} பத்தி {when} ஃபாலோ அப் பண்ணணும்.",
}

# Intents whose amount is worth stating in the message.
_SHOW_AMOUNT = {"pay", "auto_debit", "renew", "mature", "follow_up"}


def format_date(d: date) -> str:
    """'5 Dec 2026'. Built by hand: %-d is not supported on Windows."""
    return f"{d.day} {d.strftime('%b %Y')}"


def format_money(amount: Decimal | float | None, currency: str | None) -> str | None:
    if amount is None:
        return None
    value = Decimal(str(amount))
    if (currency or "INR").upper() == "INR":
        whole = value == value.to_integral_value()
        return f"₹{value:,.0f}" if whole else f"₹{value:,.2f}"
    return f"{currency.upper()} {value:,.2f}"


def event_time(occurrence, reminder) -> time:
    """The event's own clock time: when it was sent, plus the lead."""
    lead = timedelta(minutes=int(getattr(reminder, "lead_minutes", 0) or 0))
    return (occurrence.local_due_at + lead).time()


def _days_ahead(occurrence) -> int:
    if occurrence.stage == "advance" and occurrence.offset_days:
        return occurrence.offset_days
    return 0


def _anchor(occurrence) -> date:
    return occurrence.anchor_date or occurrence.local_due_at.date()


def when_phrase(occurrence, language: str = "english") -> str:
    """'today', 'tomorrow, 5 Dec 2026' or 'in 3 days, on 5 Dec 2026'."""
    days = _days_ahead(occurrence)
    anchor = format_date(_anchor(occurrence))
    if language == "tamil":
        if days == 0:
            return "இன்று"
        if days == 1:
            return f"நாளை ({anchor})"
        return f"இன்னும் {days} நாட்களில் ({anchor})"
    if days == 0:
        return "today"
    if days == 1:
        return f"tomorrow, {anchor}"
    return f"in {days} days, on {anchor}"


def _spoken_when_ta(occurrence) -> str:
    days = _days_ahead(occurrence)
    if days == 0:
        return "இன்னைக்கு"
    if days == 1:
        return "நாளைக்கு"
    return f"இன்னும் {days} நாள்ல"


def lead_sentence(reminder, occurrence, language: str = "english") -> str:
    """The first sentence the person reads. English, or written Tamil."""
    intent = reminder.effective_intent
    title = reminder.title
    tamil = language == "tamil"

    if occurrence.stage == "overdue":
        anchor = format_date(_anchor(occurrence))
        if tamil:
            if intent == "pay":
                return (
                    f"உங்கள் {title} செலுத்த வேண்டிய தேதி {anchor}. ஏற்கனவே "
                    "செலுத்தியிருந்தால், 'முடிந்தது' இணைப்பைத் தட்டவும்; நாங்கள் "
                    "நினைவூட்டுவதை நிறுத்துவோம்."
                )
            return (
                f"உங்கள் {title} பற்றிய தொடர் நினைவூட்டல் இது. இதன் தேதி {anchor}. "
                "ஏற்கனவே முடிந்திருந்தால், 'முடிந்தது' இணைப்பைத் தட்டவும்; நாங்கள் "
                "நினைவூட்டுவதை நிறுத்துவோம்."
            )
        if intent == "pay":
            return (
                f"Your {title} payment was due on {anchor}. If you "
                "have already paid, tap Paid and we will stop reminding you."
            )
        return (
            f"This is a follow-up about {title}, which was due on {anchor}. If it "
            "is already done, tap Done and we will stop reminding you."
        )

    table = _LEAD_TA if tamil else _LEAD
    template = table.get(intent, table["custom"])
    at = event_time(occurrence, reminder).strftime("%H:%M")
    sentence = template.format(title=title, when=when_phrase(occurrence, language), at=at)
    return sentence[0].upper() + sentence[1:]


def spoken_lead(reminder, occurrence, name: str, language: str) -> str | None:
    """
    The call's opening sentence in spoken Tamil, or None for a language that
    has no intent wording yet (the caller then uses the generic opening).
    """
    if language != "tamil":
        return None
    intent = reminder.effective_intent
    title = reminder.title
    if occurrence.stage == "overdue":
        anchor = format_date(_anchor(occurrence))
        return (
            f"{name}, {title} பத்தி ஒரு நினைவூட்டல். அது {anchor} அன்னைக்கு "
            "பண்ண வேண்டியது. ஏற்கனவே முடிஞ்சிருந்தா சொல்லுங்க."
        )
    if occurrence.stage == "advance" and intent == "take":
        intent = "do"
    at = event_time(occurrence, reminder).strftime("%H:%M")
    return _SPOKEN_TA.get(intent, _SPOKEN_TA["custom"]).format(
        name=name, title=title, when=_spoken_when_ta(occurrence), at=at
    )


_DETAIL_LABELS = {
    "english": ("Amount", "Instructions", "Why this reminder"),
    "tamil": ("தொகை", "வழிமுறைகள்", "இந்த நினைவூட்டல் ஏன்"),
}


def detail_lines(reminder, language: str = "english") -> list[str]:
    """Amount, reason and instructions: each only if given, never empty."""
    amount_label, instructions_label, reason_label = _DETAIL_LABELS.get(
        language, _DETAIL_LABELS["english"]
    )
    lines: list[str] = []
    intent = reminder.effective_intent
    money = format_money(getattr(reminder, "amount", None), getattr(reminder, "currency", None))
    if money and intent in _SHOW_AMOUNT:
        lines.append(f"{amount_label}: {money}")
    instructions = getattr(reminder, "instructions", None)
    if instructions:
        # Word for word. For medicine this is the prescription as entered.
        lines.append(f"{instructions_label}: {instructions}")
    # The same reason WhatsApp gives: the user's, else the preset's, else
    # (for renewals and expiries) the intent's default.
    from app.services.reminder_presets import resolve_reason

    reason = resolve_reason(reminder, language).text
    if reason:
        lines.append(f"{reason_label}: {reason}")
    return lines


def subject(reminder, occurrence, language: str = "english") -> str:
    tamil = language == "tamil"
    if occurrence.stage == "overdue":
        return f"{reminder.title} — {'தொடர் நினைவூட்டல்' if tamil else 'follow-up'}"
    if _days_ahead(occurrence):
        return f"{reminder.title} — {when_phrase(occurrence, language)}"
    return f"{'நினைவூட்டல்' if tamil else 'Reminder'}: {reminder.title}"


# The call opening in Telugu, Kannada and Malayalam keeps the three shapes
# already checked by a speaker until those languages get their own wording.
# Tamil uses spoken_lead() above.
def spoken_shape(intent: str, stage: str | None) -> str:
    if stage in ("advance", "overdue"):
        return "generic"
    if intent == "take":
        return "take"
    if intent == "pay":
        return "pay"
    return "generic"
