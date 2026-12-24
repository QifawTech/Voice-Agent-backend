"""
Voice Agent Platform — Choosing the WhatsApp template for one reminder

The problem: the wrong template is worse than no message.

"Your passport is due on 15 Jun 2026" sent nine months before a 12 Mar 2027
expiry gives the wrong date. "It is time to take your BP tablet" sent two
days early is false. "Your bill is still unpaid" after the person paid in
cash is an accusation. Each of those is what happens when the template is
picked by category alone, or when a missing template is papered over.

So one function decides, and delivery and the preview both call it:

    resolve_template(person, reminder, occurrence, book)

How it decides
--------------
1. What is it for, and which moment is this? (intent and stage)
2. Which templates can say that truthfully? The intent's own template first
   (the amount version first when there is an amount), then a general one
   only if its wording is still true for this intent.
3. For each, in the person's language first and then English: is there
   wording, can every blank be filled, has Meta approved it for this
   account, and does Meta's approved wording still have the same blanks?
4. The first that passes is sent. If none passes, nothing is sent: the
   reason is recorded and the escalation ladder moves on to the next channel.
   There is never a "close enough" template.
"""

import re
from dataclasses import dataclass, field

from app.models.occurrence import Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.services import reminder_intents
from app.services.intent_wording import event_time, format_money
from app.services.reminder_presets import resolve_reason
from app.services.whatsapp_approvals import ApprovalBook
from app.services.whatsapp_templates import (
    LANGUAGE_NAMES,
    TEMPLATES,
    TemplateMessage,
    _format_date,
    _SPECS,
    actual_due_date,
    button_payload,
    clean_value,
    fill,
    meta_language,
)

# Intents where "As you asked, this is your reminder about X on <date> at
# <time>" is true: the time is the event's own time. For a birthday or a bill
# the time is only when we chose to remind, and printing it as the event's
# time would mislead.
_TIMED = {"take", "do", "custom", "attend", "depart"}

# Intents where the older "Your X is due on <date>" is true.
_DUE_IS_TRUE = {
    "take", "do", "custom", "pay", "submit", "renew", "service",
    "refill", "health_check", "follow_up", "collect",
}


def candidates(intent: str, stage: str) -> list[str]:
    """The templates that can say this truthfully, best first."""
    if stage == "overdue":
        spec = TEMPLATES["overdue_reminder"]
        return [spec.name] if intent in spec.intents else []
    names = [s.name for s in _SPECS if intent in s.intents and stage in s.stages and s.sendable]
    if intent in _TIMED:
        names.append("custom_reminder")
    if intent in _DUE_IS_TRUE:
        names.append("reminder_due")
    return list(dict.fromkeys(names))


def values_for(
    reminder: Reminder, occurrence: Occurrence, language: str = "en"
) -> dict[str, str | None]:
    """Everything a blank can hold, for this moment and language. None when unknown."""
    invoice = getattr(reminder, "invoice", None)
    if invoice is not None and getattr(invoice, "amount", None) is not None:
        money = format_money(invoice.amount, "INR")
    else:
        money = format_money(getattr(reminder, "amount", None), getattr(reminder, "currency", None))
    return {
        "title": clean_value(reminder.title),
        "date": _format_date(actual_due_date(reminder, occurrence)),
        "time": event_time(occurrence, reminder).strftime("%H:%M"),
        "amount": money,
        # The user's words, else the preset's default, else the intent's.
        # Never "" or spaces: resolve_reason returns None for those.
        "reason": resolve_reason(reminder, language, for_whatsapp=True).text,
    }


@dataclass
class Resolution:
    """What will be sent, or why nothing will."""

    message: TemplateMessage | None
    reason: str | None
    intent: str
    stage: str
    language: str  # the person's language, as Meta names it
    approval_source: str
    values: dict[str, str | None] = field(default_factory=dict)
    # Where the reason came from: "user", "preset", "intent", or None.
    reason_source: str | None = None
    tried: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def sendable(self) -> bool:
        return self.message is not None


def _blank_count(body: str) -> int:
    return len(set(re.findall(r"\{\{(\d+)\}\}", body)))


MARKETING_OFF = "Meta filed it as MARKETING, and marketing templates are off for this agent"


def _check(spec, language, values, book: ApprovalBook, allow_marketing: bool = False):
    """(live template, None) if usable, else (None, why not)."""
    lang_name = LANGUAGE_NAMES.get(language, language)
    text = spec.texts.get(language)
    if text is None:
        return None, f"no {lang_name} wording prepared yet"
    missing = [key for key in text.params if not values.get(key)]
    if missing:
        return None, f"needs {', '.join(missing)}, which this reminder does not have"
    live = book.live(spec.name, language)
    if live is None:
        if book.source == "synced":
            return None, f"not on Meta in {lang_name} (not submitted, or deleted)"
        return None, f"not known to be approved in {lang_name} (not yet checked with Meta)"
    if live.status != "APPROVED":
        return None, f"Meta status is {live.status}, not APPROVED"
    # A reminder must not turn into a marketing message without the owner
    # deciding it. See services/whatsapp_preferences.py.
    if (live.category or "").upper() == "MARKETING" and not allow_marketing:
        return None, MARKETING_OFF
    if live.body and _blank_count(live.body) != len(text.params):
        return None, (
            f"Meta's approved wording has {_blank_count(live.body)} blanks, ours fills "
            f"{len(text.params)}; check the template before sending"
        )
    if len(live.buttons) != len(spec.actions):
        return None, (
            f"Meta's approved template has {len(live.buttons)} buttons, ours expects "
            f"{len(spec.actions)}; a tap could mean the wrong thing"
        )
    return live, None


def resolve_template(
    *,
    person: Person,
    reminder: Reminder,
    occurrence: Occurrence,
    book: ApprovalBook | None = None,
    language: str | None = None,
    allow_marketing: bool = False,
) -> Resolution:
    """
    Pick the template for this moment and fill it, or say why none fits.

    allow_marketing: the agent owner's choice (whatsapp_preferences). Off,
    a template Meta filed as MARKETING is skipped like an unapproved one.
    """
    book = book or ApprovalBook.assumed()
    wanted = language or meta_language(person.language)
    intent = reminder_intents.effective_intent(reminder)
    stage = getattr(occurrence, "stage", None) or "due"
    values = values_for(reminder, occurrence, wanted)
    names = candidates(intent, stage)

    resolution = Resolution(
        message=None,
        reason=None,
        intent=intent,
        stage=stage,
        language=wanted,
        approval_source=book.source,
        values=values,
    )
    if not names:
        resolution.reason = (
            f"No WhatsApp template is meant for a {stage} reminder of this kind "
            f"({intent}), so WhatsApp was skipped."
        )
        return resolution

    languages = [wanted] + (["en"] if wanted != "en" else [])
    for lang in languages:
        # The reason follows the language of the message: a Tamil message
        # gets the Tamil default, an English one the English default. A
        # reason the user typed is used as typed in both.
        values = values_for(reminder, occurrence, lang)
        for name in names:
            spec = TEMPLATES[name]
            live, why_not = _check(spec, lang, values, book, allow_marketing)
            resolution.tried.append(
                {"template": name, "language": lang, "result": why_not or "approved"}
            )
            if live is None:
                continue

            text = spec.texts[lang]
            params = tuple(values[key] for key in text.params)
            # Last line of defence: Meta refuses an empty blank, and the whole
            # message with it. _check already requires every value; this makes
            # sure no future change can post one.
            if any(not (p or "").strip() for p in params):
                resolution.tried[-1]["result"] = "a blank would be empty"
                continue
            resolution.values = values
            resolution.message = TemplateMessage(
                name=name,
                language=lang,
                params=params,
                button_payloads=tuple(
                    button_payload(action, occurrence.id) for action in spec.actions
                ),
                body=live.body or text.body,
                buttons=live.buttons or text.buttons,
                category=live.category or spec.category,
            )
            _add_warnings(resolution, spec, text, live, names, wanted, reminder)
            _add_book_warnings(resolution, book)
            return resolution

    # Name the best template this reminder could have used: skip ones it
    # could never fill (the amount version, for a bill with no amount).
    first = next(
        (t for t in resolution.tried if not t["result"].startswith("needs ")),
        resolution.tried[0],
    )
    _add_book_warnings(resolution, book)
    resolution.reason = (
        "WhatsApp skipped: no approved template can say this truthfully yet. "
        f"Best fit {first['template']} ({LANGUAGE_NAMES.get(first['language'], first['language'])}): "
        f"{first['result']}."
    )
    return resolution


def _add_warnings(resolution, spec, text, live, names, wanted, reminder) -> None:
    lang = resolution.message.language
    if lang != wanted:
        resolution.warnings.append(
            f"No approved {LANGUAGE_NAMES.get(wanted, wanted)} template fits, so this "
            "goes in English."
        )
    if spec.name != names[0]:
        resolution.warnings.append(
            f"Uses the general {spec.name} template because {names[0]} is not available."
        )
    category = live.category or spec.category
    if category and category != "UTILITY":
        resolution.warnings.append(
            f"Meta has filed {spec.name} as {category}, not UTILITY: it costs more and "
            "Meta may limit how often it is delivered."
        )
    if live.body and live.body != text.body:
        resolution.warnings.append(
            "Meta's approved wording differs from the prepared wording. This shows "
            "Meta's, which is what will be sent."
        )
    if "reason" in text.params:
        why = resolve_reason(reminder, lang, for_whatsapp=True)
        resolution.reason_source = why.source
        resolution.warnings.extend(why.notes)
        if why.source == "preset":
            resolution.warnings.append("No reason was given, so the preset's default reason is used.")
        elif why.source == "intent":
            resolution.warnings.append("No reason was given, so the general default reason is used.")
    left_out = [
        label
        for label, value in (
            ("instructions", getattr(reminder, "instructions", None)),
            ("reason", getattr(reminder, "reason", None) if "reason" not in text.params else None),
            ("notes", getattr(reminder, "notes", None)),
        )
        if value
    ]
    if left_out:
        resolution.warnings.append(
            f"WhatsApp templates cannot carry {', '.join(left_out)}; they are in the "
            "email and the call."
        )


def _add_book_warnings(resolution: Resolution, book: ApprovalBook) -> None:
    """What the owner should know about the approvals themselves."""
    skipped = sorted({t["template"] for t in resolution.tried if t["result"] == MARKETING_OFF})
    if skipped:
        resolution.warnings.append(
            f"Skipped {', '.join(skipped)}: Meta filed {'it' if len(skipped) == 1 else 'them'} "
            "as MARKETING, and this agent does not allow marketing templates."
        )
    if book.is_stale():
        resolution.warnings.append(
            f"Template approvals were last checked with Meta on {book.synced_at:%d %b %Y %H:%M} UTC, "
            "which is old. Meta may have changed them since; refresh to be sure."
        )


def prepared_message(
    name: str, language: str, values: dict[str, str | None], occurrence: Occurrence
) -> dict | None:
    """
    Our prepared wording for a template, filled, whether or not Meta approved it.

    For the preview only: it shows what a reminder will say once the template
    is approved. Never sent.
    """
    spec = TEMPLATES.get(name)
    text = spec.texts.get(language) if spec else None
    if text is None:
        return None
    missing = [key for key in text.params if not values.get(key)]
    return {
        "template": name,
        "language": language,
        "message": fill(text.body, [values.get(key) or f"[{key}]" for key in text.params]),
        "buttons": list(text.buttons),
        "missing": missing,
    }
