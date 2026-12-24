"""
Tests for WhatsApp template choice, approval checks, the preview, and the
approval sync.

The problems these guard against, each one a real way this goes wrong:

  - A nine-month passport warning naming the day it was sent, not the expiry.
  - "It is time to take your tablet" sent two days early.
  - A birthday sent as "Your Amma's birthday is due on...".
  - A follow-up that says "still pending" when the person may have paid.
  - A template Meta never approved, posted anyway, failing at Meta and
    costing the sending number its quality score.
  - Meta changing an approved template (more blanks, refiled as marketing)
    and us filling it as if nothing happened.
  - A preview that shows one thing while delivery sends another.
  - A preview that quietly writes rows or sends a message.

Part 1 needs no database. Part 2 runs against the isolated test database.

    docker compose -f docker-compose.test.yml up -d
    python test_whatsapp_resolver.py
"""

import asyncio
import os
import re
import sys
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx  # noqa: E402
from sqlalchemy import delete, func, select  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.database import async_session_factory  # noqa: E402
from app.models.account import Account  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.invoice import Invoice  # noqa: E402
from app.models.occurrence import Occurrence  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.reminder import Reminder  # noqa: E402
from app.models.whatsapp_template_status import WhatsAppTemplateStatus, WhatsAppTemplateSync  # noqa: E402
from app.schemas.reminder import check_schedule  # noqa: E402
from app.services import message_builder  # noqa: E402
from app.services.channels.whatsapp import WhatsAppChannel  # noqa: E402
from app.services.occurrence_generator import generate  # noqa: E402
from app.services.reminder_intents import INTENTS, allows_overdue  # noqa: E402
from app.services.reminder_presets import PRESETS  # noqa: E402
from app.services.whatsapp_approvals import ApprovalBook, SyncError, load_book, sync  # noqa: E402
from app.services.whatsapp_resolver import candidates, resolve_template  # noqa: E402
from app.services.whatsapp_templates import (  # noqa: E402
    SUBMISSION_SET,
    TEMPLATES,
    LiveTemplate,
    lint,
    submission_batch,
)

IST = "Asia/Kolkata"
NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
_checks = 0
_failures: list[str] = []


def check(label, ok, detail=""):
    global _checks
    _checks += 1
    if ok:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  — {detail}")
        _failures.append(label)


def rule(**fields) -> Reminder:
    r = Reminder()
    r.id = uuid.uuid4()
    r.title = fields.pop("title", "Thing")
    r.category = fields.pop("category", "personal")
    r.intent = fields.pop("intent", None)
    r.schedule_kind = fields.pop("schedule_kind", "once")
    r.rrule = fields.pop("rrule", None)
    r.due_date = fields.pop("due_date", None)
    r.warn_before_days = fields.pop("warn_before_days", [])
    r.follow_up_days = fields.pop("follow_up_days", None)
    r.lead_minutes = fields.pop("lead_minutes", 0)
    r.time_of_day = fields.pop("time_of_day", time(9, 0))
    r.timezone = IST
    r.notes = fields.pop("notes", None)
    r.amount = fields.pop("amount", None)
    r.currency = fields.pop("currency", None)
    r.reason = fields.pop("reason", None)
    r.instructions = fields.pop("instructions", None)
    assert not fields, fields
    return r


def moment(spec) -> Occurrence:
    o = Occurrence()
    o.id = uuid.uuid4()
    o.due_at = spec.due_at
    o.local_due_at = spec.local_due_at
    o.offset_days = spec.offset_days
    o.stage = spec.stage
    o.anchor_date = spec.anchor_date
    return o


def amma(language="english") -> Person:
    p = Person()
    p.id = uuid.uuid4()
    p.name = "Amma"
    p.language = language
    p.phone = "+919840000001"
    p.whatsapp = "+919840000001"
    return p


def all_approved(*, only=None, languages=("en", "ta")) -> ApprovalBook:
    """A book where Meta has approved our exact wording (optionally a subset)."""
    templates = {}
    for name, spec in TEMPLATES.items():
        if only is not None and name not in only:
            continue
        for lang, text in spec.texts.items():
            if lang not in languages:
                continue
            templates[(name, lang)] = LiveTemplate(name, lang, "APPROVED", "UTILITY", text.body, text.buttons)
    return ApprovalBook(source="synced", synced_at=NOW, templates=templates)


def stage_moment(r, stage, horizon=400):
    specs = [s for s in generate(r, horizon_days=horizon, now=NOW) if s.stage == stage]
    return moment(specs[0]) if specs else None


# =================================================================== part 1


def test_registry_policy():
    print("\n1. The 21 templates keep Meta's rules and ours")
    check("21 templates prepared", len(SUBMISSION_SET) == 21, len(SUBMISSION_SET))
    batch = submission_batch()
    check("42 submissions: English and Tamil", len(batch) == 42, len(batch))
    problems = {
        (n, l): lint(TEMPLATES[n], l) for n in SUBMISSION_SET for l in ("en", "ta") if lint(TEMPLATES[n], l)
    }
    check("every wording passes the policy check", not problems, problems)
    for item in batch:
        blanks = item["components"][0]["text"].count("{{")
        examples = item["components"][0]["example"]["body_text"][0]
        if blanks != len(examples):
            check(f"{item['name']} ({item['language']}) has one example per blank", False, examples)
    check("every submission has one example per blank", True)
    check("every submission is filed as UTILITY", all(i["category"] == "UTILITY" for i in batch))

    covered = {i for n in SUBMISSION_SET for i in TEMPLATES[n].intents}
    creatable = {k for k, v in INTENTS.items() if v.creatable}
    check("every creatable intent has a template of its own", creatable <= covered, creatable - covered)

    overdue = TEMPLATES["overdue_reminder"]
    check(
        "the overdue template covers exactly the intents that allow follow-ups",
        set(overdue.intents) == {k for k in creatable if allows_overdue(k)},
        set(overdue.intents),
    )
    check("overdue wording is conditional", "If it is already done" in overdue.texts["en"].body)
    for name in SUBMISSION_SET:
        body = TEMPLATES[name].texts["en"].body.lower()
        for word in ("unpaid", "pending", "not done", "you have not paid", "free "):
            if word in body:
                check(f"{name} never says '{word}'", False, body)
    check("no template claims unpaid, pending or free", True)
    cancel = TEMPLATES["cancellation_deadline"].texts["en"].body
    check("cancellation sends people to the terms instead of promising no charge",
          "check its terms for any charges" in cancel, cancel)
    check("delivery only ever says expected", "expected to arrive" in TEMPLATES["delivery_expected"].body)
    check("an information-only occasion has no buttons", TEMPLATES["occasion_due"].actions == ())


def test_every_preset_maps():
    print("\n2. All 190 presets reach a template of their own, at every stage, in English and Tamil")
    book = all_approved()
    bad: list[str] = []
    seen_templates: set[str] = set()
    for p in PRESETS:
        due = date(2027, 2, 20) if p.schedule_kind in ("once", "expiry") else None
        hh, mm = (int(x) for x in p.time_of_day.split(":"))
        warn = check_schedule(
            p.schedule_kind, p.rrule, due, list(p.warn_before_days),
            follow_up_days=list(p.follow_up_days), lead_minutes=p.lead_minutes, intent=p.intent,
        )
        amounts = [None, Decimal("1200")] if p.intent in ("pay", "auto_debit") else [None]
        for amount in amounts:
            r = rule(
                title=p.label, category=p.category, intent=p.intent, schedule_kind=p.schedule_kind,
                rrule=p.rrule, due_date=due, warn_before_days=warn,
                follow_up_days=list(p.follow_up_days) or None, lead_minutes=p.lead_minutes,
                time_of_day=time(hh, mm), amount=amount,
            )
            specs = generate(r, horizon_days=400, now=NOW)
            for stage in {s.stage for s in specs}:
                o = moment(next(s for s in specs if s.stage == stage))
                for language in ("english", "tamil"):
                    res = resolve_template(person=amma(language), reminder=r, occurrence=o, book=book)
                    names = candidates(p.intent, stage)
                    want = names[0] if amount or not names[0].endswith("amount_due") else names[1]
                    if res.message is None:
                        bad.append(f"{p.id}/{stage}/{language}: {res.reason}")
                        continue
                    seen_templates.add(res.message.name)
                    if any(not (v or "").strip() for v in res.message.params):
                        bad.append(f"{p.id}/{stage}/{language}: an empty blank {res.message.params}")
                    if res.message.name != want:
                        bad.append(f"{p.id}/{stage}: got {res.message.name}, wanted {want}")
                    if res.message.language != ("ta" if language == "tamil" else "en"):
                        bad.append(f"{p.id}/{stage}: sent in {res.message.language}")
                    if res.values["date"] != f"{o.anchor_date.day} {o.anchor_date:%b %Y}":
                        bad.append(f"{p.id}/{stage}: date {res.values['date']} is not {o.anchor_date}")
                    if amount and p.intent == "pay" and stage != "overdue" and res.message.name != "payment_amount_due":
                        bad.append(f"{p.id}: amount given but {res.message.name} chosen")
    check("every preset, stage and language resolves to its own template", not bad, bad[:8])
    check(
        "together they use all 21 templates except custom_reminder's general fallback role",
        set(SUBMISSION_SET) - seen_templates <= {"custom_reminder"} or not (set(SUBMISSION_SET) - seen_templates),
        set(SUBMISSION_SET) - seen_templates,
    )


def test_truthful_candidates():
    print("\n3. Only templates whose wording is true for this moment are considered")
    check("a follow-up after the date can only use the overdue template",
          candidates("pay", "overdue") == ["overdue_reminder"])
    check("a birthday never falls back to 'is due on' or a clock time",
          candidates("celebrate", "due") == ["occasion_due"])
    check("medicine two days early never says 'it is time to take'",
          not {"medicine_due", "medicine_reminder"} & set(candidates("take", "advance")))
    check("medicine tries the new medicine_reminder first, then the older approved medicine_due",
          candidates("take", "due")[:2] == ["medicine_reminder", "medicine_due"], candidates("take", "due"))
    check("a bill can fall back to the older approved reminder_due",
          candidates("pay", "due") == ["payment_amount_due", "payment_due", "reminder_due"])
    check("an appointment may fall back to the general reminder, which states its time",
          candidates("attend", "due") == ["appointment_due", "custom_reminder"])
    check("a Vasool chase keeps reminder_due", candidates("collect", "due") == ["reminder_due"])


def test_approval_rules():
    print("\n4. Meta's real approval decides, and nothing unapproved is sent")
    bill = rule(title="electricity bill", intent="pay", schedule_kind="once", due_date=date(2027, 1, 5),
                warn_before_days=[2], follow_up_days=[3])
    due = stage_moment(bill, "due")

    res = resolve_template(person=amma(), reminder=bill, occurrence=due)
    check("before any sync, a bill uses the approved reminder_due", res.message and res.message.name == "reminder_due",
          res.reason)
    check("and says why it is not the payment template",
          any("general reminder_due" in w for w in res.warnings), res.warnings)
    check("the preview is Meta's approved wording, filled",
          res.message.preview() == "Your electricity bill is due on 5 Jan 2027. Please tap below once done.",
          res.message.preview())

    tablet = rule(title="BP tablet", intent="take", schedule_kind="repeating", rrule="FREQ=DAILY",
                  time_of_day=time(21, 0))
    res = resolve_template(person=amma(), reminder=tablet, occurrence=stage_moment(tablet, "due", 5))
    check("before a sync, medicine skips the MARKETING medicine_due and uses reminder_due",
          res.message and res.message.name == "reminder_due", res.message and res.message.name)
    check("and says it skipped a marketing template", any("Skipped medicine_due" in w for w in res.warnings),
          res.warnings)
    res = resolve_template(person=amma(), reminder=tablet, occurrence=stage_moment(tablet, "due", 5),
                           allow_marketing=True)
    check("with the owner's yes, the MARKETING medicine_due is used", res.message.name == "medicine_due")
    check("and warns that Meta filed it as MARKETING", any("MARKETING" in w for w in res.warnings), res.warnings)
    check("in Meta's own wording", res.message.preview() == "Time for your BP tablet. Please tap below once taken.",
          res.message.preview())
    res = resolve_template(person=amma(), reminder=tablet, occurrence=stage_moment(tablet, "due", 5),
                           book=all_approved(only={"medicine_reminder", "medicine_due"}, languages=("en",)))
    check("once medicine_reminder is approved, it is used instead", res.message.name == "medicine_reminder",
          res.message and res.message.name)
    check("with its new wording", res.message.preview()
          == "It is time to take your BP tablet. Please tap Taken after you take it.", res.message.preview())

    res = resolve_template(person=amma("tamil"), reminder=bill, occurrence=due)
    check("a Tamil speaker gets English while no Tamil template is approved", res.message.language == "en")
    check("and the warning says so", any("Tamil" in w and "English" in w for w in res.warnings), res.warnings)

    res = resolve_template(person=amma("tamil"), reminder=bill, occurrence=due, book=all_approved())
    check("once Tamil is approved, a Tamil speaker gets Tamil", res.message.language == "ta")
    check("in Tamil wording", "செலுத்த வேண்டிய தேதி 5 Jan 2027" in res.message.preview(), res.message.preview())

    birthday = rule(title="Amma's birthday", intent="celebrate", schedule_kind="once", due_date=date(2027, 3, 12))
    res = resolve_template(person=amma(), reminder=birthday, occurrence=stage_moment(birthday, "due"))
    check("a birthday with no approved occasion template is not sent at all", res.message is None)
    check("and the reason names the template it needs", "occasion_due" in (res.reason or ""), res.reason)

    res = resolve_template(person=amma(), reminder=bill, occurrence=stage_moment(bill, "overdue"))
    check("a follow-up with no approved overdue template is not sent", res.message is None)
    check("rather than borrowing 'is due on' for a date already past", "overdue_reminder" in (res.reason or ""),
          res.reason)

    pending = all_approved()
    pending.templates[("payment_due", "en")] = LiveTemplate(
        "payment_due", "en", "PENDING", "UTILITY", TEMPLATES["payment_due"].body, ("Paid", "Remind me later"))
    pending.templates.pop(("reminder_due", "en"), None)
    res = resolve_template(person=amma(), reminder=bill, occurrence=due, book=pending)
    check("a PENDING template is never used", res.message is None or res.message.name != "payment_due")
    check("the attempt records Meta's status",
          any(t["template"] == "payment_due" and "PENDING" in t["result"] for t in res.tried), res.tried)

    changed = all_approved(only={"payment_due"})
    changed.templates[("payment_due", "en")] = LiveTemplate(
        "payment_due", "en", "APPROVED", "UTILITY", "Your {{1}} of {{2}} is due on {{3}}. Tap Paid.",
        ("Paid", "Remind me later"))
    res = resolve_template(person=amma(), reminder=bill, occurrence=due, book=changed)
    check("if Meta's approved wording has different blanks, it is not filled blindly", res.message is None)
    check("and the reason says the blanks differ", "blanks" in (res.reason or ""), res.reason)

    refiled = all_approved(only={"payment_due"})
    refiled.templates[("payment_due", "en")] = LiveTemplate(
        "payment_due", "en", "APPROVED", "MARKETING", TEMPLATES["payment_due"].body, ("Paid", "Remind me later"))
    res = resolve_template(person=amma(), reminder=bill, occurrence=due, book=refiled)
    check("a template Meta refiled as marketing is not used without the owner's yes", res.message is None,
          res.message and res.message.name)
    check("and the reason says so", "MARKETING" in (res.reason or ""), res.reason)
    res = resolve_template(person=amma(), reminder=bill, occurrence=due, book=refiled, allow_marketing=True)
    check("with the owner's yes it sends, with a warning",
          res.message and any("MARKETING" in w for w in res.warnings), res.warnings)

    with_amount = rule(title="electricity bill", intent="pay", schedule_kind="once", due_date=date(2027, 1, 5),
                       amount=Decimal("2350.50"))
    res = resolve_template(person=amma(), reminder=with_amount, occurrence=stage_moment(with_amount, "due"),
                           book=all_approved())
    check("with an amount, the amount template is used", res.message.name == "payment_amount_due")
    check("and the amount reads as rupees",
          res.message.preview().startswith("Your electricity bill payment of ₹2,350.50 is due on 5 Jan 2027"),
          res.message.preview())

    noted = rule(title="BP tablet", intent="take", schedule_kind="repeating", rrule="FREQ=DAILY",
                 instructions="1 tablet after food")
    res = resolve_template(person=amma(), reminder=noted, occurrence=stage_moment(noted, "due", 5),
                           book=all_approved())
    check("instructions are never squeezed into a template blank",
          "after food" not in res.message.preview(), res.message.preview())
    check("the preview says where they go instead", any("instructions" in w for w in res.warnings), res.warnings)


def test_event_dates():
    print("\n5. Advance reminders name the event's date, not the day they are sent")
    book = all_approved()
    passport = rule(title="passport", intent="expire", schedule_kind="expiry", due_date=date(2027, 12, 12),
                    warn_before_days=[270, 30])
    early = stage_moment(passport, "advance")
    res = resolve_template(person=amma(), reminder=passport, occurrence=early, book=book)
    check("the 270-day warning is sent in March", early.local_due_at.date() == date(2027, 3, 17),
          early.local_due_at)
    check("but names 12 Dec 2027", res.values["date"] == "12 Dec 2027", res.values)
    check("in the message itself", "expires on 12 Dec 2027" in res.message.preview(), res.message.preview())

    bill = rule(title="gas bill", intent="pay", schedule_kind="repeating", rrule="FREQ=MONTHLY;BYMONTHDAY=5",
                warn_before_days=[2], follow_up_days=[3])
    advance, overdue = stage_moment(bill, "advance"), stage_moment(bill, "overdue")
    check("the warning on the 3rd names the 5th",
          advance.local_due_at.day == 3 and resolve_template(person=amma(), reminder=bill, occurrence=advance,
                                                             book=book).values["date"].startswith("5 "))
    res = resolve_template(person=amma(), reminder=bill, occurrence=overdue, book=book)
    check("the follow-up on the 8th names the 5th too",
          overdue.local_due_at.day == 8 and res.values["date"].startswith("5 "), res.values)
    check("and uses the conditional overdue wording", res.message.name == "overdue_reminder")

    # An older moment with no anchor: a 00:30 appointment warned at 23:30.
    appointment = rule(title="scan", intent="attend", schedule_kind="repeating", rrule="FREQ=WEEKLY",
                       time_of_day=time(0, 30), lead_minutes=60)
    o = Occurrence()
    o.id = uuid.uuid4()
    o.local_due_at = datetime(2027, 1, 4, 23, 30)
    o.stage = None
    o.anchor_date = None
    res = resolve_template(person=amma(), reminder=appointment, occurrence=o, book=book)
    check("a lead time across midnight names the next day", res.values["date"] == "5 Jan 2027", res.values)
    check("and the event's own time", res.values["time"] == "00:30", res.values)


def test_values_are_safe():
    print("\n6. Values Meta would refuse are cleaned, not sent broken")
    r = rule(title="electricity\nbill\t\t  for    Amma", intent="pay", schedule_kind="once", due_date=date(2027, 1, 5))
    res = resolve_template(person=amma(), reminder=r, occurrence=stage_moment(r, "due"), book=all_approved())
    check("new lines, tabs and long gaps become single spaces",
          res.values["title"] == "electricity bill for Amma", res.values["title"])
    r = rule(title="x" * 250, intent="pay", schedule_kind="once", due_date=date(2027, 1, 5))
    res = resolve_template(person=amma(), reminder=r, occurrence=stage_moment(r, "due"), book=all_approved())
    check("a very long title is shortened", len(res.values["title"]) <= 100, len(res.values["title"]))
    r = rule(title="{{2}} trick", intent="pay", schedule_kind="once", due_date=date(2027, 1, 5))
    res = resolve_template(person=amma(), reminder=r, occurrence=stage_moment(r, "due"), book=all_approved())
    check("a title that looks like a blank stays as typed in the preview",
          res.message.preview().startswith("Your {{2}} trick payment"), res.message.preview())


def test_vasool_unchanged():
    print("\n7. A Vasool chase still sends what it sent before")
    chase = rule(title="November tuition", category="business", schedule_kind="expiry", due_date=date(2026, 11, 10))
    chase.invoice = Invoice(due_on=date(2026, 11, 10), amount=Decimal("4500"))
    o = Occurrence()
    o.id = uuid.uuid4()
    o.local_due_at = datetime(2026, 11, 17, 11, 0)
    o.stage = None
    o.anchor_date = None
    res = resolve_template(person=amma(), reminder=chase, occurrence=o)
    check("a chase uses reminder_due", res.message and res.message.name == "reminder_due", res.reason)
    check("naming the invoice's due date", res.message.params == ("November tuition", "10 Nov 2026"),
          res.message.params)


def test_reasons():
    print("\n11. Renewal and expiry reminders always say why, and never send an empty reason")
    from app.schemas.reminder import ReminderCreate
    from app.services.reminder_presets import INTENT_REASONS, PRESET_REASONS, PRESETS_BY_ID, resolve_reason

    book = all_approved()
    due = date(2027, 12, 12)

    def renew(**kw):
        return rule(title="passport", intent="renew", schedule_kind="expiry", due_date=due,
                    warn_before_days=[270, 0], **kw)

    def send(r, language="english", stage="advance", b=book):
        return resolve_template(person=amma(language), reminder=r, occurrence=stage_moment(r, stage), book=b)

    r = renew(reason="Needed for the US trip in March")
    res = send(r)
    check("the user's own reason is used", res.values["reason"] == "Needed for the US trip in March", res.values)
    check("and read in the message",
          "Reason for this reminder: Needed for the US trip in March. Please tap Renewed" in res.message.preview(),
          res.message.preview())
    check("its source is the user", res.reason_source == "user", res.reason_source)
    check("a typed reason is kept as typed in a Tamil message",
          send(r, "tamil").message.params[2] == "Needed for the US trip in March")

    res = send(renew(reason="  Needed   for the trip.  "))
    check("spaces are tidied and the full stop is not doubled", res.values["reason"] == "Needed for the trip",
          res.values["reason"])

    for blank in ("", "   ", "\n\t", " . "):
        res = send(renew(reason=blank))
        check(f"a reason of {blank!r} counts as no reason",
              res.reason_source == "intent" and res.values["reason"] == INTENT_REASONS["renew"][0], res.values)

    r = renew()
    r.preset_id = "passport"
    res = send(r)
    check("no reason: the preset's default", res.values["reason"] == PRESET_REASONS["passport"][0]
          and res.reason_source == "preset", res.values)
    check("and the preview says it is a default", any("preset's default" in w for w in res.warnings), res.warnings)
    res = send(r, "tamil")
    check("in Tamil, the preset's Tamil default", res.message.language == "ta"
          and res.message.params[2] == PRESET_REASONS["passport"][1], res.message.params)
    check("inside the Tamil sentence", "இந்த நினைவூட்டலுக்கான காரணம்: " + PRESET_REASONS["passport"][1]
          in res.message.preview(), res.message.preview())

    res = send(renew())
    check("no reason and no preset: the intent's default", res.reason_source == "intent"
          and res.values["reason"] == INTENT_REASONS["renew"][0], res.values)
    exp = rule(title="warranty", intent="expire", schedule_kind="expiry", due_date=due, warn_before_days=[30])
    res = resolve_template(person=amma("tamil"), reminder=exp, occurrence=stage_moment(exp, "advance"), book=book)
    check("expiry has its own default, in Tamil too", res.message.name == "expiry_warning"
          and res.message.params[2] == INTENT_REASONS["expire"][1], res.message.params)

    english_only = all_approved(languages=("en",))
    r = renew()
    r.preset_id = "passport"
    res = send(r, "tamil", b=english_only)
    check("if only English is approved, a Tamil speaker's English message carries the English reason",
          res.message.language == "en" and res.message.params[2] == PRESET_REASONS["passport"][0],
          res.message.params)

    r = renew(reason="Renew now and get a 20% discount")
    r.preset_id = "passport"
    res = send(r)
    check("a reason with marketing words is not put in a utility template",
          res.values["reason"] == PRESET_REASONS["passport"][0], res.values)
    check("the preview says why", any("discount" in w and "marketing" in w for w in res.warnings), res.warnings)
    email = message_builder.build(reminder=r, person=amma(), occurrence=stage_moment(r, "advance"), channel="email")
    check("email keeps the user's own words", "20% discount" in email.body)

    res = send(renew(reason="x " * 120))
    check("a very long reason is shortened for WhatsApp", len(res.values["reason"]) <= 150
          and any("shortened" in w for w in res.warnings), len(res.values["reason"]))

    r = rule(title="gas bill", intent="pay", schedule_kind="once", due_date=date(2027, 1, 5))
    check("intents without a reason blank get no invented reason", resolve_reason(r).text is None)

    email = message_builder.build(reminder=renew(), person=amma(), occurrence=stage_moment(renew(), "advance"),
                                  channel="email")
    check("email gives the same default reason", f"Why this reminder: {INTENT_REASONS['renew'][0]}" in email.body,
          email.body)
    email = message_builder.build(reminder=renew(), person=amma("tamil"),
                                  occurrence=stage_moment(renew(), "advance"), channel="email")
    check("a Tamil email gives it in Tamil", f"இந்த நினைவூட்டல் ஏன்: {INTENT_REASONS['renew'][1]}" in email.body,
          email.body)

    print("   defaults")
    expiry_presets = [p for p in PRESETS if p.intent in ("renew", "expire")]
    missing = [p.id for p in expiry_presets if not (p.reason and p.reason_ta)]
    check("every renewal and expiry preset has an English and a Tamil default", not missing, missing)
    for pid in ("passport", "visa", "health_insurance", "vehicle_insurance", "driving_licence", "domain_renewal",
                "membership"):
        check(f"{pid} has a default reason", pid in PRESET_REASONS)
    claims = ("fee", "fine", "penalt", "illegal", "law", "legal", "mandatory", "compulsory", "week", "day",
              "month", "interest", "charge", "stop working", "lose", "jail", "cancelled")
    bad = [(k, v) for k, (v, _ta) in {**PRESET_REASONS, **INTENT_REASONS}.items()
           if any(re.search(rf"\b{c}", v.lower()) for c in claims)]
    check("no default invents a legal rule, a money consequence or a processing time", not bad, bad)
    check("no default reads as marketing",
          all(resolve_reason(rule(title="x", intent="renew", reason=v)).text == v.rstrip(".")
              for v, _ in PRESET_REASONS.values()))
    tamil_claims = ("அபராதம்", "கட்டணம்", "சட்ட", "வாரம்", "நாட்கள்", "மாதம்")
    bad = [k for k, (_en, ta) in {**PRESET_REASONS, **INTENT_REASONS}.items() if any(c in ta for c in tamil_claims)]
    check("nor does any Tamil default", not bad, bad)

    print("   schema")
    base = {"person_id": str(uuid.uuid4()), "title": "passport", "category": "documents", "intent": "renew",
            "schedule_kind": "expiry", "due_date": "2027-12-12", "channel_ladder": ["email"]}
    check("a reminder needs no reason", ReminderCreate(**base).reason is None)
    check("a known preset is kept", ReminderCreate(**base, preset_id="passport").preset_id == "passport")
    check("an empty preset is none", ReminderCreate(**base, preset_id="  ").preset_id is None)
    try:
        ReminderCreate(**base, preset_id="no_such_preset")
        check("an unknown preset is refused", False)
    except Exception as exc:  # noqa: BLE001
        check("an unknown preset is refused", "Unknown preset" in str(exc), str(exc)[:120])


def configure_whatsapp():
    os.environ["WHATSAPP_PHONE_NUMBER_ID"] = "123456"
    os.environ["WHATSAPP_ACCESS_TOKEN"] = "EAA-test-token"
    get_settings.cache_clear()


def unconfigure_whatsapp():
    os.environ.pop("WHATSAPP_PHONE_NUMBER_ID", None)
    os.environ.pop("WHATSAPP_ACCESS_TOKEN", None)
    get_settings.cache_clear()


class _Response:
    status_code = 200

    def json(self):
        return {"messages": [{"id": "wamid.TEST"}]}


class _Client:
    def __init__(self):
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def post(self, url, json=None, headers=None):
        self.calls.append(json)
        return _Response()


async def test_delivery_uses_the_resolver():
    print("\n8. Delivery sends exactly what the resolver chose, and nothing when it chose nothing")
    configure_whatsapp()
    try:
        birthday = rule(title="Amma's birthday", intent="celebrate", schedule_kind="once", due_date=date(2027, 3, 12))
        o = stage_moment(birthday, "due")
        client = _Client()

        async def assumed(_wa):
            return ApprovalBook.assumed()

        channel = WhatsAppChannel(client_factory=lambda: client, book_loader=assumed)
        msg = message_builder.build(reminder=birthday, person=amma(), occurrence=o, channel="whatsapp")
        result = await channel.send(person=amma(), reminder=birthday, occurrence=o, message=msg)
        check("with no approved template the send is skipped", result.status == "skipped", result.status)
        check("so the ladder moves on, with the reason recorded", "occasion_due" in (result.error or ""), result.error)
        check("and nothing went to Meta", client.calls == [])

        async def approved(_wa):
            return all_approved()

        channel = WhatsAppChannel(client_factory=lambda: client, book_loader=approved)
        bill = rule(title="electricity bill", intent="pay", schedule_kind="once", due_date=date(2027, 1, 5),
                    warn_before_days=[2])
        early = stage_moment(bill, "advance")
        msg = message_builder.build(reminder=bill, person=amma("tamil"), occurrence=early, channel="whatsapp")
        result = await channel.send(person=amma("tamil"), reminder=bill, occurrence=early, message=msg)
        sent = client.calls[-1]["template"]
        check("an approved Tamil template is sent", result.status == "sent" and sent["language"]["code"] == "ta")
        check("as payment_due", sent["name"] == "payment_due", sent["name"])
        params = [p["text"] for p in sent["components"][0]["parameters"]]
        check("with the bill's own date in the blanks", params == ["electricity bill", "5 Jan 2027"], params)
        check("and one tap payload per button", sum(c["type"] == "button" for c in sent["components"]) == 2)
    finally:
        unconfigure_whatsapp()


# =================================================================== part 2


class Fixture:
    async def setup(self):
        suffix = uuid.uuid4().hex[:8]
        self.waba = f"test-waba-{suffix}"
        async with async_session_factory() as session:
            account = Account(name=f"WA test {suffix}", slug=f"wa-test-{suffix}", platform="standalone")
            session.add(account)
            await session.flush()
            agent = Agent(account_id=account.id, type="nudge", name="WA", slug=f"wa-{suffix}", is_active=True)
            session.add(agent)
            await session.flush()
            person = Person(agent_id=agent.id, name="Amma", email="amma@example.test", language="tamil",
                            timezone=IST, consent_confirmed_at=datetime.now(timezone.utc),
                            consent_confirmed_by="test-suite")
            session.add(person)
            await session.flush()
            self.account_id, self.agent_id, self.person_id = account.id, agent.id, person.id
            await session.commit()

    async def teardown(self):
        async with async_session_factory() as session:
            await session.execute(delete(Account).where(Account.id == self.account_id))
            await session.execute(
                delete(WhatsAppTemplateStatus).where(WhatsAppTemplateStatus.business_account_id.like(f"{self.waba}%"))
            )
            await session.execute(
                delete(WhatsAppTemplateSync).where(WhatsAppTemplateSync.business_account_id.like(f"{self.waba}%"))
            )
            await session.commit()


def _meta(pages):
    """A stand-in for Meta's template list, served page by page."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method != "GET":
            return httpx.Response(405)
        index = int(request.url.params.get("page", "0"))
        page = pages[index]
        if isinstance(page, int):
            return httpx.Response(page, json={"error": {"message": "Invalid OAuth access token."}})
        body = {"data": page}
        if index + 1 < len(pages):
            body["paging"] = {"next": f"https://graph.facebook.com/v21.0/x/message_templates?page={index + 1}"}
        return httpx.Response(200, json=body)

    return handler, calls


def _item(name, lang, status="APPROVED", category="UTILITY"):
    text = TEMPLATES[name].texts[lang]
    return {
        "id": f"id-{name}-{lang}", "name": name, "language": lang, "status": status, "category": category,
        "components": [{"type": "BODY", "text": text.body},
                       {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": b} for b in text.buttons]}],
    }


async def test_sync(fx: Fixture):
    print("\n9. Syncing reads Meta (GET only) and replaces what we knew")
    handler, calls = _meta([[_item("payment_due", "en"), _item("payment_due", "ta")],
                            [_item("overdue_reminder", "en", status="PENDING")]])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with async_session_factory() as db:
            check("before a sync the account uses the pre-sync book",
                  (await load_book(db, fx.waba)).source == "assumed")
            report = await sync(db, business_account_id=fx.waba, access_token="t", api_version="v21.0", client=client)
    check("both pages were read", report.templates == 3 and len(calls) == 2, (report.templates, len(calls)))
    check("only GET requests were made", all(c.method == "GET" for c in calls))
    async with async_session_factory() as db:
        book = await load_book(db, fx.waba)
    check("the book is now from Meta", book.source == "synced" and book.synced_at is not None)
    check("approved Tamil is recorded", book.live("payment_due", "ta").status == "APPROVED")
    check("pending is recorded as pending", book.live("overdue_reminder", "en").status == "PENDING")
    check("the old pre-sync guesses are gone", book.live("reminder_due", "en") is None)

    handler, _ = _meta([[_item("payment_due", "en")]])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with async_session_factory() as db:
            await sync(db, business_account_id=fx.waba, access_token="t", api_version="v21.0", client=client)
            book = await load_book(db, fx.waba)
    check("a template deleted at Meta disappears on the next sync", book.live("payment_due", "ta") is None)

    handler, _ = _meta([401])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with async_session_factory() as db:
            try:
                await sync(db, business_account_id=fx.waba, access_token="bad", api_version="v21.0", client=client)
                check("a refused sync raises", False)
            except SyncError as exc:
                check("a refused sync raises a readable error", "Invalid OAuth" in str(exc), str(exc))
            book = await load_book(db, fx.waba)
    check("and what we knew is kept", book.live("payment_due", "en") is not None)


async def test_preview_api(fx: Fixture):
    print("\n10. The preview over HTTP: same resolver, nothing sent, nothing saved")
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.middleware.auth import get_current_user
    from app.routes.whatsapp_templates import router

    app = FastAPI()
    app.include_router(router)
    owner = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=fx.account_id,
                            email="owner@example.test")
    app.dependency_overrides[get_current_user] = lambda: owner

    async with async_session_factory() as db:
        before = (await db.execute(select(func.count()).select_from(Reminder))).scalar_one()
        before_occ = (await db.execute(select(func.count()).select_from(Occurrence))).scalar_one()

    due = (datetime.now(timezone.utc) + timedelta(days=20)).date()
    draft = {
        "person_id": str(fx.person_id), "title": "electricity bill", "category": "bills", "intent": "pay",
        "schedule_kind": "once", "due_date": due.isoformat(), "time_of_day": "09:00",
        "warn_before_days": [2], "follow_up_days": [3], "amount": "2350", "channel_ladder": ["whatsapp"],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        r = await client.post(f"/api/v1/agents/{fx.agent_id}/reminders/whatsapp-preview", json=draft)
        body = r.json()
        check("the preview answers", r.status_code == 200, r.text[:300])
        stages = {s["stage"]: s for s in body.get("stages", [])}
        check("it shows advance, due and follow-up", set(stages) == {"advance", "due", "overdue"}, set(stages))
        due_text = f"{due.day} {due:%b %Y}"
        check("the advance warning names the due date",
              stages["advance"]["event_date"] == due_text, stages["advance"]["event_date"])
        check("WhatsApp not set up is reported, not hidden", body["whatsapp_ready"] is False and body["setup_note"])
        check("the Tamil person is previewed in Tamil wording once approved",
              stages["due"]["prepared"]["language"] == "ta"
              and "₹2,350" in stages["due"]["prepared"]["message"], stages["due"]["prepared"])
        check("the unapproved follow-up is shown as not sendable, with the reason",
              stages["overdue"]["sendable"] is False and "overdue_reminder" in stages["overdue"]["reason"],
              stages["overdue"])
        check("the approved fallback is shown exactly as it will be sent",
              stages["due"]["message"] == f"Your electricity bill is due on {due_text}. Please tap below once done.",
              stages["due"]["message"])

        r = await client.post(f"/api/v1/agents/{fx.agent_id}/reminders/whatsapp-preview",
                              json={**draft, "person_id": None, "language": "english",
                                    "intent": "celebrate", "follow_up_days": None, "title": "Amma's birthday"})
        check("a preview works before a person is chosen", r.status_code == 200, r.text[:200])

        r = await client.post(f"/api/v1/agents/{fx.agent_id}/reminders/whatsapp-preview",
                              json={**draft, "intent": "celebrate"})
        check("a birthday with follow-ups is refused, as on save", r.status_code == 422, r.status_code)

        r = await client.get(f"/api/v1/agents/{fx.agent_id}/whatsapp-templates")
        rows = r.json().get("templates", [])
        check("the template list answers", r.status_code == 200 and len(rows) >= 43, len(rows))
        tamil = [x for x in rows if x["name"] == "payment_due" and x["language"] == "ta"]
        check("and shows Tamil as not submitted yet", tamil and tamil[0]["meta_status"] == "NOT_SUBMITTED", tamil)

        r = await client.get("/api/v1/whatsapp-templates/submission")
        check("the submission export has 42 templates and no problems",
              r.status_code == 200 and r.json()["count"] == 42
              and not any(t["policy_problems"] for t in r.json()["templates"]), r.text[:200])

        r = await client.post(f"/api/v1/agents/{fx.agent_id}/whatsapp-templates/sync")
        check("a sync with WhatsApp not set up is refused with the reason", r.status_code == 409, r.text[:200])

    async with async_session_factory() as db:
        after = (await db.execute(select(func.count()).select_from(Reminder))).scalar_one()
        after_occ = (await db.execute(select(func.count()).select_from(Occurrence))).scalar_one()
    check("no reminder was saved by previewing", after == before, (before, after))
    check("no moment was saved by previewing", after_occ == before_occ, (before_occ, after_occ))


async def test_preview_matches_delivery(fx: Fixture):
    print("\n12. The preview and a real send fill in exactly the same words")
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.middleware.auth import get_current_user
    from app.routes.whatsapp_templates import router
    from app.services.reminder_presets import PRESET_REASONS
    from app.services.whatsapp_templates import fill

    handler, _ = _meta([[_item("renewal_due", "en"), _item("renewal_due", "ta"), _item("expiry_warning", "en")]])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with async_session_factory() as db:
            await sync(db, business_account_id=fx.waba, access_token="t", api_version="v21.0", client=client)

    configure_whatsapp()
    os.environ["WHATSAPP_BUSINESS_ACCOUNT_ID"] = fx.waba
    get_settings.cache_clear()
    try:
        app = FastAPI()
        app.include_router(router)
        owner = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=fx.account_id,
                                email="owner@example.test")
        app.dependency_overrides[get_current_user] = lambda: owner
        due = (datetime.now(timezone.utc) + timedelta(days=200)).date()
        draft = {"person_id": str(fx.person_id), "title": "passport", "category": "documents",
                 "intent": "renew", "schedule_kind": "expiry", "due_date": due.isoformat(),
                 "time_of_day": "09:00", "warn_before_days": [90, 0], "preset_id": "passport",
                 "channel_ladder": ["whatsapp"]}

        for reason, expected in ((None, PRESET_REASONS["passport"][1]), ("Needed for the US trip", "Needed for the US trip")):
            body = {**draft, "reason": reason}
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
                r = await http.post(f"/api/v1/agents/{fx.agent_id}/reminders/whatsapp-preview", json=body)
            data = r.json()
            stage = next((s for s in data.get("stages", []) if s["stage"] == "advance"), None)
            label = "custom" if reason else "default"
            check(f"[{label}] the preview answers with WhatsApp set up", r.status_code == 200
                  and data["whatsapp_ready"] and data["approval_source"] == "synced", r.text[:200])
            check(f"[{label}] the preview sends renewal_due in Tamil", stage and stage["template"] == "renewal_due"
                  and stage["language"] == "ta", stage)
            check(f"[{label}] with the expected reason", stage["why_this_reminder"] == expected, stage["why_this_reminder"])
            check(f"[{label}] and says where it came from",
                  stage["why_source"] == ("user" if reason else "preset"), stage["why_source"])

            reminder = rule(title="passport", category="documents", intent="renew", schedule_kind="expiry",
                            due_date=due, warn_before_days=[90, 0], reason=reason)
            reminder.preset_id = "passport"
            spec = next(s for s in generate(reminder, horizon_days=400) if s.stage == "advance")
            person = amma("tamil")
            client = _Client()
            channel = WhatsAppChannel(client_factory=lambda: client)  # reads the synced rows, like production
            msg = message_builder.build(reminder=reminder, person=person, occurrence=moment(spec), channel="whatsapp")
            result = await channel.send(person=person, reminder=reminder, occurrence=moment(spec), message=msg)
            sent = client.calls[-1]["template"] if client.calls else {}
            params = [p["text"] for p in sent.get("components", [{}])[0].get("parameters", [])]
            check(f"[{label}] delivery sent it", result.status == "sent", result.error)
            check(f"[{label}] delivery's blanks are the preview's blanks",
                  params == list(stage["params"].values()), (params, stage["params"]))
            check(f"[{label}] word for word",
                  fill(TEMPLATES["renewal_due"].texts["ta"].body, params) == stage["message"], stage["message"])
            check(f"[{label}] no blank is empty", all(p.strip() for p in params), params)
    finally:
        os.environ.pop("WHATSAPP_BUSINESS_ACCOUNT_ID", None)
        unconfigure_whatsapp()


async def _rows(waba):
    async with async_session_factory() as db:
        rows = (await db.execute(select(WhatsAppTemplateStatus).where(
            WhatsAppTemplateStatus.business_account_id == waba))).scalars().all()
        state = await db.get(WhatsAppTemplateSync, waba)
    return {(r.name, r.language): r for r in rows}, state


async def _seed(fx, waba, items):
    handler, _ = _meta([items])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with async_session_factory() as db:
            from app.services.whatsapp_approvals import sync_and_record

            await sync_and_record(db, business_account_id=waba, access_token="t", api_version="v21.0",
                                  client=client, trigger="manual")


async def test_sync_failures_keep_good_data(fx: Fixture):
    print("\n13. A failed sync keeps the last good statuses, and says it failed")
    from app.services.whatsapp_approvals import sync_and_record, sync_all

    waba = f"{fx.waba}-fail"
    await _seed(fx, waba, [_item("payment_due", "en"), _item("renewal_due", "en", status="PENDING")])
    rows, state = await _rows(waba)
    check("a good sync records success", state and state.last_success_at and state.last_error is None
          and state.failures_in_a_row == 0 and state.last_trigger == "manual")

    handler, _ = _meta([401])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with async_session_factory() as db:
            try:
                await sync_and_record(db, business_account_id=waba, access_token="expired", api_version="v21.0",
                                      client=client, trigger="scheduled")
                check("a refused sync raises", False)
            except SyncError as exc:
                check("a refused sync raises with Meta's words", "401" in str(exc), str(exc))
    after, state2 = await _rows(waba)
    check("the statuses are exactly as before", {k: (r.status, r.category) for k, r in after.items()}
          == {k: (r.status, r.category) for k, r in rows.items()})
    check("the last good sync time is kept", state2.last_success_at == state.last_success_at)
    check("the error is recorded", "401" in (state2.last_error or ""), state2.last_error)
    check("and counted", state2.failures_in_a_row == 1 and state2.last_trigger == "scheduled")
    async with async_session_factory() as db:
        book = await load_book(db, waba)
    check("delivery still uses the last good statuses", book.source == "synced"
          and book.live("payment_due", "en").status == "APPROVED")

    # The scheduled run for every account, with the network blocked by testenv:
    # it must never raise, and must record the failure instead of wiping rows.
    configure_whatsapp()
    os.environ["WHATSAPP_BUSINESS_ACCOUNT_ID"] = waba
    get_settings.cache_clear()
    try:
        results = await sync_all(async_session_factory, trigger="scheduled")
    finally:
        os.environ.pop("WHATSAPP_BUSINESS_ACCOUNT_ID", None)
        unconfigure_whatsapp()
    check("the scheduled sync includes the platform account", waba in results, results)
    check("and reports its failure instead of raising", results.get(waba, "").startswith("failed"), results)
    after2, state3 = await _rows(waba)
    check("the statuses survive the failed scheduled run", set(after2) == set(rows))
    check("two failures in a row", state3.failures_in_a_row == 2)

    await _seed(fx, waba, [_item("payment_due", "en")])
    _, state4 = await _rows(waba)
    check("the next good sync clears the error", state4.last_error is None and state4.failures_in_a_row == 0)


async def test_sync_targets_and_schedule(fx: Fixture):
    print("\n14. The scheduler syncs every account, on an interval the owner can set")
    import json as json_mod

    from app.models.channel_setting import ChannelSetting
    from app.scheduler import SchedulerService
    from app.services.security import encrypt_token
    from app.services.whatsapp_approvals import accounts_to_sync

    own = f"{fx.waba}-own"
    async with async_session_factory() as db:
        db.add(ChannelSetting(agent_id=fx.agent_id, channel="whatsapp", is_enabled=True,
                              config={"phone_number_id": "999", "business_account_id": own},
                              secrets_encrypted=encrypt_token(json_mod.dumps({"access_token": "agent-token"}))))
        await db.commit()
    configure_whatsapp()
    os.environ["WHATSAPP_BUSINESS_ACCOUNT_ID"] = fx.waba
    get_settings.cache_clear()
    try:
        async with async_session_factory() as db:
            targets = {t.business_account_id: t for t in await accounts_to_sync(db)}
    finally:
        os.environ.pop("WHATSAPP_BUSINESS_ACCOUNT_ID", None)
        unconfigure_whatsapp()
        async with async_session_factory() as db:
            await db.execute(delete(ChannelSetting).where(ChannelSetting.agent_id == fx.agent_id))
            await db.commit()
    check("the platform account is synced", fx.waba in targets)
    check("an agent's own account is synced with its own token", own in targets
          and targets[own].access_token == "agent-token")

    for minutes, expect in (("360", True), ("0", False)):
        os.environ["WHATSAPP_TEMPLATE_SYNC_MINUTES"] = minutes
        get_settings.cache_clear()
        service = SchedulerService()
        service._register_jobs()
        job = service.scheduler.get_job("whatsapp_template_sync")
        check(f"sync every {minutes} minutes: job {'present' if expect else 'absent'}", (job is not None) == expect)
        if job is not None:
            check("its interval is the setting", job.trigger.interval == timedelta(minutes=360), job.trigger)
    os.environ.pop("WHATSAPP_TEMPLATE_SYNC_MINUTES", None)
    get_settings.cache_clear()


def test_stale_approvals():
    print("\n15. Old approval data is still used, and says it is old")
    tablet = rule(title="electricity bill", intent="pay", schedule_kind="once", due_date=date(2027, 1, 5))
    fresh = all_approved(only={"payment_due"}, languages=("en",))
    fresh.synced_at = datetime.now(timezone.utc) - timedelta(hours=2)
    old = all_approved(only={"payment_due"}, languages=("en",))
    old.synced_at = datetime.now(timezone.utc) - timedelta(hours=100)
    check("two hours old is not stale", not fresh.is_stale())
    check("a hundred hours old is stale", old.is_stale())
    check("never synced is not called stale (it is 'assumed')", not ApprovalBook.assumed().is_stale())
    res = resolve_template(person=amma(), reminder=tablet, occurrence=stage_moment(tablet, "due"), book=old)
    check("stale approvals are still used", res.message and res.message.name == "payment_due")
    check("with a warning to refresh", any("refresh" in w for w in res.warnings), res.warnings)
    check("a stale limit of 0 turns the warning off", not old.is_stale(hours=0))


async def test_template_webhook(fx: Fixture):
    print("\n16. Meta's template webhook updates status and category at once")
    import hashlib
    import hmac
    import json as json_mod

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.routes.whatsapp import router as webhook_router
    from app.services.whatsapp_approvals import apply_webhook_change

    waba = f"{fx.waba}-hook"
    await _seed(fx, waba, [_item("renewal_due", "en", status="PENDING"),
                           _item("expiry_warning", "en", status="PENDING")])

    async with async_session_factory() as db:
        out = await apply_webhook_change(db, waba, "message_template_status_update", {
            "event": "APPROVED", "message_template_id": "x", "message_template_name": "renewal_due",
            "message_template_language": "en", "reason": "NONE"})
    rows, _ = await _rows(waba)
    check("APPROVED arrives and the row changes", rows[("renewal_due", "en")].status == "APPROVED", out)

    async with async_session_factory() as db:
        out = await apply_webhook_change(db, waba, "message_template_status_update", {
            "event": "FLAGGED", "message_template_name": "renewal_due", "message_template_language": "en"})
    rows, _ = await _rows(waba)
    check("FLAGGED is a quality warning: still APPROVED", rows[("renewal_due", "en")].status == "APPROVED", out)

    async with async_session_factory() as db:
        out = await apply_webhook_change(db, waba, "message_template_status_update", {
            "event": "APPROVED", "message_template_name": "brand_new", "message_template_language": "en"})
        n = (await db.execute(select(func.count()).select_from(WhatsAppTemplateStatus).where(
            WhatsAppTemplateStatus.business_account_id == waba))).scalar()
    check("an unknown template is not invented; the next sync reads it", "unknown" in out and n == 3, (out, n))

    # Over HTTP, signed with the app secret, the way Meta sends it.
    os.environ["WHATSAPP_APP_SECRET"] = "app-secret"
    get_settings.cache_clear()
    try:
        app = FastAPI()
        app.include_router(webhook_router)
        payload = {"object": "whatsapp_business_account", "entry": [{"id": waba, "changes": [
            {"field": "template_category_update", "value": {
                "message_template_id": "id-expiry_warning-en", "message_template_name": "expiry_warning",
                "message_template_language": "en", "previous_category": "UTILITY", "new_category": "MARKETING"}},
            {"field": "message_template_status_update", "value": {
                "event": "REJECTED", "message_template_name": "renewal_due", "message_template_language": "en",
                "reason": "INCORRECT_CATEGORY"}}]}]}
        body = json_mod.dumps(payload).encode()
        good = "sha256=" + hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
            bad = await http.post("/api/v1/webhooks/whatsapp", content=body,
                                  headers={"X-Hub-Signature-256": "sha256=" + "0" * 64})
            r = await http.post("/api/v1/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": good})
    finally:
        os.environ.pop("WHATSAPP_APP_SECRET", None)
        get_settings.cache_clear()
    rows, _ = await _rows(waba)
    check("an unsigned template change is refused", bad.status_code == 403, bad.status_code)
    check("a signed one is accepted", r.status_code == 200, r.status_code)
    check("the category change is applied", rows[("expiry_warning", "en")].category == "MARKETING")
    check("the rejection is applied, with Meta's reason", rows[("renewal_due", "en")].status == "REJECTED"
          and rows[("renewal_due", "en")].rejected_reason == "INCORRECT_CATEGORY")


async def test_refused_at_send(fx: Fixture):
    print("\n17. A template Meta refuses at send time is not tried again until the next sync")
    waba = f"{fx.waba}-send"
    await _seed(fx, waba, [_item("payment_due", "en"), _item("payment_due", "ta")])

    class Paused:
        status_code = 400

        def json(self):
            return {"error": {"code": 132015, "message": "Template is paused"}}

    class Client(_Client):
        async def post(self, url, json=None, headers=None):
            self.calls.append(json)
            return Paused()

    configure_whatsapp()
    os.environ["WHATSAPP_BUSINESS_ACCOUNT_ID"] = waba
    get_settings.cache_clear()
    try:
        bill = rule(title="electricity bill", intent="pay", schedule_kind="once", due_date=date(2027, 1, 5))
        moment_ = stage_moment(bill, "due")
        person = amma()
        client = Client()
        channel = WhatsAppChannel(client_factory=lambda: client)
        msg = message_builder.build(reminder=bill, person=person, occurrence=moment_, channel="whatsapp")
        result = await channel.send(person=person, reminder=bill, occurrence=moment_, message=msg)
    finally:
        os.environ.pop("WHATSAPP_BUSINESS_ACCOUNT_ID", None)
        unconfigure_whatsapp()
    sent_lang = client.calls[0]["template"]["language"]["code"] if client.calls else None
    rows, _ = await _rows(waba)
    check("the send failed with a sentence", result.status == "failed" and "paused" in (result.error or "").lower(),
          result.error)
    check("that template is marked unavailable", rows[("payment_due", sent_lang)].status == "UNAVAILABLE",
          rows[("payment_due", sent_lang)].status if sent_lang else None)
    async with async_session_factory() as db:
        book = await load_book(db, waba)
    res = resolve_template(person=person, reminder=bill, occurrence=moment_, book=book, language=sent_lang)
    check("the next send does not use it", res.message is None or res.message.name != "payment_due"
          or res.message.language != sent_lang)
    await _seed(fx, waba, [_item("payment_due", "en"), _item("payment_due", "ta")])
    rows, _ = await _rows(waba)
    check("the next sync puts back what Meta says", rows[("payment_due", sent_lang)].status == "APPROVED")


async def test_marketing_switch_api(fx: Fixture):
    print("\n18. Marketing templates are off until the owner turns them on, on the dashboard")
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.middleware.auth import get_current_user
    from app.routes.whatsapp_templates import router

    await _seed(fx, fx.waba, [_item("expiry_warning", "en", category="MARKETING"),
                              _item("renewal_due", "en")])
    configure_whatsapp()
    os.environ["WHATSAPP_BUSINESS_ACCOUNT_ID"] = fx.waba
    get_settings.cache_clear()
    try:
        app = FastAPI()
        app.include_router(router)
        owner = SimpleNamespace(id=uuid.uuid4(), role="account_admin", account_id=fx.account_id,
                                email="owner@example.test")
        app.dependency_overrides[get_current_user] = lambda: owner
        due = (datetime.now(timezone.utc) + timedelta(days=200)).date()
        draft = {"person_id": str(fx.person_id), "title": "warranty", "category": "documents", "intent": "expire",
                 "schedule_kind": "expiry", "due_date": due.isoformat(), "warn_before_days": [30],
                 "channel_ladder": ["whatsapp"], "language": "english"}
        base = f"/api/v1/agents/{fx.agent_id}"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
            listing = (await http.get(f"{base}/whatsapp-templates")).json()
            off = (await http.post(f"{base}/reminders/whatsapp-preview", json=draft)).json()
            switched = await http.put(f"{base}/whatsapp-templates/settings", json={"allow_marketing": True})
            on = (await http.post(f"{base}/reminders/whatsapp-preview", json=draft)).json()
            listing_on = (await http.get(f"{base}/whatsapp-templates")).json()
            await http.put(f"{base}/whatsapp-templates/settings", json={"allow_marketing": False})
    finally:
        os.environ.pop("WHATSAPP_BUSINESS_ACCOUNT_ID", None)
        unconfigure_whatsapp()
    row = next(t for t in listing["templates"] if t["name"] == "expiry_warning" and t["language"] == "en")
    check("the list says marketing is off", listing["allow_marketing"] is False)
    check("the list shows the last sync", listing["sync"]["last_success_at"] is not None
          and listing["sync"]["sync_every_minutes"] == 360 and listing["approvals_stale"] is False, listing["sync"])
    check("a MARKETING template is shown as held back", row["held_back_as_marketing"] and not row["usable"], row)
    stage_off = off["stages"][0]
    check("the preview skips it while marketing is off", stage_off["sendable"] is False
          and "MARKETING" in (stage_off.get("reason") or ""), stage_off)
    check("the owner's switch is saved", switched.status_code == 200 and switched.json()["allow_marketing"] is True)
    stage_on = on["stages"][0]
    check("then the preview uses it, with a warning", stage_on["sendable"] and stage_on["template"] == "expiry_warning"
          and any("MARKETING" in w for w in stage_on["warnings"]), stage_on)
    check("and the list shows it usable", next(t for t in listing_on["templates"] if t["name"] == "expiry_warning"
                                               and t["language"] == "en")["usable"])
    async with async_session_factory() as db:
        agent = await db.get(Agent, fx.agent_id)
    check("the switch lives on the agent and is off again", agent.voice_config["whatsapp_templates"]
          == {"allow_marketing": False})


async def main() -> int:
    test_registry_policy()
    test_every_preset_maps()
    test_truthful_candidates()
    test_approval_rules()
    test_event_dates()
    test_values_are_safe()
    test_vasool_unchanged()
    await test_delivery_uses_the_resolver()
    test_reasons()
    test_stale_approvals()

    fx = Fixture()
    await fx.setup()
    try:
        for test in (test_sync, test_preview_api, test_preview_matches_delivery,
                     test_sync_failures_keep_good_data, test_sync_targets_and_schedule, test_template_webhook,
                     test_refused_at_send, test_marketing_switch_api):
            try:
                await test(fx)
            except Exception as exc:  # noqa: BLE001
                import traceback

                traceback.print_exc()
                check(f"{test.__name__} ran", False, f"{type(exc).__name__}: {exc}")
    finally:
        await fx.teardown()

    print("\n" + "=" * 70)
    if _failures:
        print(f"{_checks - len(_failures)}/{_checks} checks passed, {len(_failures)} failed:")
        for f in _failures:
            print(f"  - {f}")
        print("=" * 70)
        return 1
    print(f"{_checks}/{_checks} checks passed")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
