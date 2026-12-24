"""
Tests for the WhatsApp channel and its webhook — phase 4.

No Meta account, no approved templates, no network, no database. The HTTP
client is faked, so these exercise the decisions the adapter makes: which
template it picks, what it puts in the slots, what it writes down when Meta
refuses, and — the part that matters most — what the public webhook refuses.

What they cannot prove: that Meta approves these templates, that a real
message is delivered, or that a real tap comes back. All three need business
verification, which takes two to four weeks and nothing here can stand in for.

Run:

    python test_reminder_whatsapp.py

Exits non-zero if any check fails, so it is safe to wire into CI.
"""

import asyncio
import hashlib
import hmac
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:5432/none")
os.environ.setdefault("SECRET_KEY", "test-secret-not-used")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key-not-used")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.config import get_settings  # noqa: E402
from app.models.occurrence import Occurrence  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.reminder import Reminder  # noqa: E402
from app.routes.whatsapp import signature_ok  # noqa: E402
from app.services import message_builder  # noqa: E402
from app.services.channels import build_channels  # noqa: E402
from app.services.channels.whatsapp import (  # noqa: E402
    WhatsAppChannel,
    normalise_number,
)
from app.services.whatsapp_templates import (  # noqa: E402
    TEMPLATES,
    build_template,
    button_payload,
    is_stop_word,
    meta_language,
    parse_payload,
)

# ---------------------------------------------------------------- harness

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def configure_whatsapp(number_id="123456", token="EAA-test-token"):
    """
    Turn the channel on, the way a real deployment does.

    Settings are cached with lru_cache, so the cache has to be cleared or the
    adapter keeps reading the unconfigured values from the first test.
    """
    os.environ["WHATSAPP_PHONE_NUMBER_ID"] = number_id
    os.environ["WHATSAPP_ACCESS_TOKEN"] = token
    get_settings.cache_clear()
    return get_settings()


def unconfigure_whatsapp():
    os.environ.pop("WHATSAPP_PHONE_NUMBER_ID", None)
    os.environ.pop("WHATSAPP_ACCESS_TOKEN", None)
    get_settings.cache_clear()


# ---------------------------------------------------------------- fakes


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    """Stands in for httpx.AsyncClient. Records what it was asked to post."""

    def __init__(self, response=None, raises=None):
        self.response = response
        self.raises = raises
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, json=None, headers=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        if self.raises is not None:
            raise self.raises
        return self.response


def amma(language="tamil", phone="+919840000000", whatsapp=None):
    """The person the whole product exists for."""
    person = Person()
    person.id = uuid.uuid4()
    person.name = "Amma"
    person.phone = phone
    person.whatsapp = whatsapp
    person.email = None
    person.language = language
    person.timezone = "Asia/Kolkata"
    person.opted_out_at = None
    return person


def tablet_reminder(person, category="medicine", title="BP tablet"):
    reminder = Reminder()
    reminder.id = uuid.uuid4()
    reminder.agent_id = uuid.uuid4()
    reminder.person_id = person.id
    reminder.title = title
    reminder.category = category
    reminder.notes = None
    reminder.timezone = "Asia/Kolkata"
    reminder.channel_ladder = ["call", "whatsapp", "email"]
    reminder.max_attempts = 3
    return reminder


def tonight(reminder, offset_days=None):
    occurrence = Occurrence()
    occurrence.id = uuid.uuid4()
    occurrence.reminder_id = reminder.id
    occurrence.due_at = datetime(2026, 11, 20, 15, 30, tzinfo=timezone.utc)
    occurrence.local_due_at = datetime(2026, 11, 20, 21, 0)
    occurrence.offset_days = offset_days
    occurrence.status = "claimed"
    occurrence.attempt_no = 0
    occurrence.attempts_made = 0
    occurrence.reminder = reminder
    return occurrence


async def send_one(channel, person, reminder, occurrence):
    message = message_builder.build(
        reminder=reminder, person=person, occurrence=occurrence, channel="whatsapp"
    )
    return await channel.send(
        person=person, reminder=reminder, occurrence=occurrence, message=message
    )


# ---------------------------------------------------------------- 1. numbers


def test_number_normalisation():
    print("\n1. A number typed by hand becomes a number Meta accepts")
    check("ten digits gets the country code", normalise_number("9876543210") == "919876543210")
    check("+91 with spaces is stripped", normalise_number("+91 98410 00000") == "919841000000")
    check("leading zero is dropped", normalise_number("09841000000") == "919841000000")
    check("already full is left alone", normalise_number("919841000000") == "919841000000")
    check("None is None", normalise_number(None) is None)
    check("empty is None", normalise_number("") is None)
    check("letters only is None", normalise_number("call me") is None)
    # A foreign number must not be mangled into an Indian one.
    check(
        "a non-Indian number is passed through",
        normalise_number("+1 415 555 0123") == "14155550123",
    )


# ---------------------------------------------------------------- 2. language


def test_language_mapping():
    print("\n2. Our language names become Meta's language codes")
    check("english", meta_language("english") == "en")
    check("tamil", meta_language("tamil") == "ta")
    check("telugu", meta_language("telugu") == "te")
    check("kannada", meta_language("kannada") == "kn")
    check("malayalam", meta_language("malayalam") == "ml")
    check("case and spaces do not matter", meta_language("  Tamil ") == "ta")
    check("unknown falls back to English", meta_language("klingon") == "en")
    check("None falls back to English", meta_language(None) == "en")
    # People created before the language picker existed are stored as "en".
    check("the old two-letter code falls back", meta_language("en") == "en")


# ---------------------------------------------------------------- 3. registry


def test_template_registry():
    print("\n3. The templates prepared for Meta are internally consistent")
    from app.services.whatsapp_templates import SUBMISSION_SET, lint

    check("21 templates are prepared for submission", len(SUBMISSION_SET) == 21, len(SUBMISSION_SET))
    check("plus the three older ones", {"reminder_due", "medicine_due", "invoice_due"} <= set(TEMPLATES)
          and len(TEMPLATES) == 24, len(TEMPLATES))
    check("the new medicine wording is submitted as medicine_reminder",
          "medicine_reminder" in SUBMISSION_SET and "medicine_due" not in SUBMISSION_SET)
    check("no template already on the account is resubmitted",
          not {"reminder_due", "medicine_due"} & set(SUBMISSION_SET))
    for name in SUBMISSION_SET:
        spec = TEMPLATES[name]
        for lang in ("en", "ta"):
            problems = lint(spec, lang)
            check(f"{name} ({lang}) passes Meta's rules", not problems, problems)
        check(
            f"{name}: every button action is known",
            all(a in {"done", "snooze"} for a in spec.actions),
            spec.actions,
        )
        check(f"{name}: at most two buttons", len(spec.actions) <= 2)
    unsendable = {n for n, s in TEMPLATES.items() if not s.sendable_today}
    check("only Vasool's invoice_due is not sendable yet", unsendable == {"invoice_due"}, unsendable)
    check(
        "the older reminder_due keeps the exact wording Meta approved",
        TEMPLATES["reminder_due"].body == "Your {{1}} is due on {{2}}. Please tap below once done.",
    )


# ---------------------------------------------------------------- 4. filling


def test_template_choice():
    print("\n4. The right template, with the right words in the blanks")
    person = amma()

    medicine = tonight(tablet_reminder(person))
    built = build_template(
        person=person, reminder=medicine.reminder, occurrence=medicine
    )
    # medicine_reminder is not approved before a sync, and the older
    # medicine_due is filed by Meta as MARKETING, which is off unless the
    # owner allows it. So the utility reminder_due carries it.
    check("before a sync, medicine uses the utility reminder_due", built.name == "reminder_due", built.name)
    check("its first slot is the title", built.params[0] == "BP tablet")
    # No Tamil template is approved yet, so it goes in English rather than not at all.
    check("with no Tamil template approved it falls back to English", built.language == "en")
    check(
        "it reads as Meta approved it",
        built.preview().startswith("Your BP tablet is due on ") and built.preview().endswith("Please tap below once done."),
        built.preview(),
    )
    allowed = build_template(
        person=person, reminder=medicine.reminder, occurrence=medicine, allow_marketing=True
    )
    check("with marketing allowed by the owner, the older medicine_due is used", allowed.name == "medicine_due")
    check(
        "in Meta's approved wording",
        allowed.preview() == "Time for your BP tablet. Please tap below once taken.",
        allowed.preview(),
    )

    bill_reminder = tablet_reminder(person, category="bill", title="electricity bill")
    bill = tonight(bill_reminder)
    built = build_template(person=person, reminder=bill_reminder, occurrence=bill)
    check("a bill picks reminder_due", built.name == "reminder_due")
    check("its slots are title and date", built.params == ("electricity bill", "20 Nov 2026"))
    check(
        "it reads correctly",
        built.preview() == "Your electricity bill is due on 20 Nov 2026. Please tap below once done.",
        built.preview(),
    )

    english = amma(language="english")
    built = build_template(person=english, reminder=bill_reminder, occurrence=bill)
    check("an English speaker gets the English template", built.language == "en")

    # Never the ones that need an amount, whatever the category.
    for category in ("renewal", "document", "personal", "business"):
        reminder = tablet_reminder(person, category=category, title="passport")
        built = build_template(
            person=person, reminder=reminder, occurrence=tonight(reminder)
        )
        check(
            f"{category} never picks an amount template",
            TEMPLATES[built.name].sendable_today,
            built.name,
        )


# ---------------------------------------------------------------- 5. payloads


def test_expiry_names_the_real_date():
    print("\n3b. An expiry warning names the expiry date, not the day it is sent")
    from datetime import date as _date

    person = amma(language="english")

    # Passport expires 12 Mar 2027. The 270-day warning fires on 15 Jun 2026.
    passport = tablet_reminder(person, category="document", title="Passport")
    passport.schedule_kind = "expiry"
    passport.due_date = _date(2027, 3, 12)
    warning = tonight(passport, offset_days=270)
    warning.local_due_at = datetime(2026, 6, 15, 9, 0)

    built = build_template(person=person, reminder=passport, occurrence=warning)
    check("the date is the expiry date", built.params[1] == "12 Mar 2027", built.params)
    check("not the day the warning is sent", "15 Jun 2026" not in built.preview(), built.preview())

    # Expiry day itself: both dates agree, and it still names the expiry date.
    on_the_day = tonight(passport, offset_days=0)
    on_the_day.local_due_at = datetime(2027, 3, 12, 9, 0)
    built = build_template(person=person, reminder=passport, occurrence=on_the_day)
    check("on the day it names the same date", built.params[1] == "12 Mar 2027", built.params)

    # A repeating bill is unchanged: the day it fires is the day it is due.
    bill = tablet_reminder(person, category="bill", title="electricity bill")
    bill.schedule_kind = "repeating"
    built = build_template(person=person, reminder=bill, occurrence=tonight(bill))
    check("a repeating bill still uses its own date", built.params[1] == "20 Nov 2026", built.params)

    # A Vasool chase step a week after the due date names the invoice's date.
    chase = tablet_reminder(person, category="business", title="November tuition")
    chase.schedule_kind = "expiry"
    chase.due_date = _date(2026, 11, 10)
    from app.models.invoice import Invoice
    chase.invoice = Invoice(due_on=_date(2026, 11, 10))
    step = tonight(chase, offset_days=7)
    step.local_due_at = datetime(2026, 11, 17, 11, 0)
    built = build_template(person=person, reminder=chase, occurrence=step)
    check("a chase names the invoice due date", built.params[1] == "10 Nov 2026", built.params)

    # Email says how long is left AND the date itself.
    email = message_builder.build(
        reminder=passport, person=person, occurrence=warning, channel="email"
    )
    check(
        "email names the expiry date too",
        "expires in about 9 months, on 12 Mar 2027" in email.body,
        email.body.splitlines()[2],
    )


def test_button_payloads():
    print("\n5. A tap comes back saying which reminder it was about")
    occurrence_id = uuid.uuid4()
    payload = button_payload("done", occurrence_id)
    check("the payload carries the action and the id", payload == f"done:{occurrence_id}")
    check("it fits Meta's 128-character cap", len(payload) <= 128, f"{len(payload)} chars")

    parsed = parse_payload(payload)
    check("it parses back", parsed == ("done", str(occurrence_id)))

    check("empty is rejected", parse_payload("") is None)
    check("None is rejected", parse_payload(None) is None)
    check("no colon is rejected", parse_payload("done") is None)
    check("no id is rejected", parse_payload("done:") is None)
    check("no action is rejected", parse_payload(f":{occurrence_id}") is None)

    person = amma()
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)
    built = build_template(person=person, reminder=reminder, occurrence=occurrence)
    check("one payload per button", len(built.button_payloads) == 2)
    check(
        "the buttons mean taken and snooze",
        [parse_payload(p)[0] for p in built.button_payloads] == ["done", "snooze"],
    )
    check(
        "both carry this occurrence",
        all(parse_payload(p)[1] == str(occurrence.id) for p in built.button_payloads),
    )


# ---------------------------------------------------------------- 6. stop


def test_stop_words():
    print("\n6. STOP means stop, and a sentence containing it does not")
    check("STOP", is_stop_word("STOP"))
    check("lower case stop", is_stop_word("stop"))
    check("padded and punctuated", is_stop_word("  Stop. "))
    check("unsubscribe", is_stop_word("unsubscribe"))
    check("cancel", is_stop_word("CANCEL"))
    check("Tamil", is_stop_word("நிறுத்து"))
    # The one that matters: opting out ends every reminder this person has,
    # medicine included, so a substring match would be a disaster.
    check(
        "a sentence containing stop is not an opt-out",
        not is_stop_word("I will stop by the chemist tomorrow"),
    )
    check("thanks is not an opt-out", not is_stop_word("thanks"))
    check("empty is not an opt-out", not is_stop_word(""))
    check("None is not an opt-out", not is_stop_word(None))


# ---------------------------------------------------------------- 7. signature


def test_webhook_signature():
    print("\n7. The webhook refuses anything Meta did not sign")
    secret = "app-secret"
    body = b'{"entry":[]}'
    good = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    check("a correct signature passes", signature_ok(body, good, secret))
    check("a tampered body fails", not signature_ok(b'{"entry":[1]}', good, secret))
    check("the wrong secret fails", not signature_ok(body, good, "other-secret"))
    check("a missing header fails", not signature_ok(body, None, secret))
    check("an empty header fails", not signature_ok(body, "", secret))
    check("the wrong algorithm prefix fails", not signature_ok(body, good.replace("sha256", "sha1"), secret))
    check("a bare hex digest with no prefix fails", not signature_ok(body, good.split("=")[1], secret))
    # The failure mode this check exists for: no secret configured must mean
    # "refuse", never "allow anything".
    check("no secret configured fails closed", not signature_ok(body, good, ""))


# ---------------------------------------------------------------- 8. sending


async def test_unconfigured_is_skipped_not_failed():
    print("\n8. Before Meta approval, the rung is skipped and the ladder climbs")
    unconfigure_whatsapp()
    person = amma()
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)

    channel = WhatsAppChannel()
    check("it reports itself unconfigured", not channel.is_configured())

    result = await send_one(channel, person, reminder, occurrence)
    check("the result is skipped", result.status == "skipped", result.status)
    check("it is not a success", not result.ok)
    check("it says why, and where to fix it", "Agent config" in (result.error or ""), result.error)

    # This is the claim the channel interface was built to make.
    check("the registry hands back the real adapter", type(build_channels()["whatsapp"]).__name__ == "WhatsAppChannel")


async def test_no_number_is_skipped():
    print("\n9. A person with no number is skipped, not failed")
    configure_whatsapp()
    person = amma(phone=None, whatsapp=None)
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)

    result = await send_one(WhatsAppChannel(), person, reminder, occurrence)
    check("skipped", result.status == "skipped", result.status)
    check("it names the person", "Amma" in (result.error or ""))


async def test_successful_send():
    print("\n10. A sent message, and what went on the wire")
    configure_whatsapp()
    person = amma(whatsapp="+919840000001")
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)

    client = FakeClient(FakeResponse(200, {"messages": [{"id": "wamid.TEST"}]}))
    channel = WhatsAppChannel(client_factory=lambda: client)
    result = await send_one(channel, person, reminder, occurrence)

    check("status is sent", result.status == "sent", result.status)
    check("the provider message id is kept", result.provider_message_id == "wamid.TEST")
    check("the recipient is the normalised number", result.recipient == "919840000001")
    check("the provider is meta-cloud", result.provider == "meta-cloud")

    sent = client.calls[0]
    body = sent["json"]
    check("the URL carries the phone number id", "/123456/messages" in sent["url"])
    check("the URL pins the API version", "/v21.0/" in sent["url"])
    check("the token is a bearer header", sent["headers"]["Authorization"] == "Bearer EAA-test-token")
    check("it is a template message", body["type"] == "template")
    # medicine_due is MARKETING on Meta and marketing is off by default.
    check("the template is named", body["template"]["name"] == "reminder_due", body["template"]["name"])
    # Tamil is not approved on the account yet: English, not silence.
    check("with no Tamil template approved, it goes in English", body["template"]["language"]["code"] == "en")

    components = body["template"]["components"]
    body_component = [c for c in components if c["type"] == "body"][0]
    check("the body slot holds the title", body_component["parameters"][0]["text"] == "BP tablet")

    buttons = [c for c in components if c["type"] == "button"]
    check("both buttons are attached", len(buttons) == 2)
    check("they are quick replies", all(b["sub_type"] == "quick_reply" for b in buttons))
    check("they are indexed from zero", [b["index"] for b in buttons] == ["0", "1"])
    check(
        "each carries its payload",
        [b["parameters"][0]["payload"].split(":")[0] for b in buttons] == ["done", "snooze"],
    )
    # Without this, the message still arrives and the buttons still show, but
    # every reply comes back empty and no reminder can be closed.
    check(
        "the payloads name this occurrence",
        all(str(occurrence.id) in b["parameters"][0]["payload"] for b in buttons),
    )

    # The owner turns marketing templates on: the same reminder now uses
    # medicine_due, which Meta filed as MARKETING.
    from app.models.agent import Agent

    reminder.agent = Agent(name="clinic", voice_config={"whatsapp_templates": {"allow_marketing": True}})
    client = FakeClient(FakeResponse(200, {"messages": [{"id": "wamid.TEST2"}]}))
    channel = WhatsAppChannel(client_factory=lambda: client)
    result = await send_one(channel, person, reminder, occurrence)
    check("with marketing allowed, it sends medicine_due",
          result.status == "sent" and client.calls[0]["json"]["template"]["name"] == "medicine_due",
          client.calls and client.calls[0]["json"]["template"]["name"])
    reminder.agent = None


async def test_meta_errors_become_sentences():
    print("\n11. A Meta error code becomes a sentence somebody can act on")
    configure_whatsapp()
    person = amma()
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)

    cases = {
        131026: "That number is not on WhatsApp, or cannot receive messages.",
        132001: "That template does not exist, or is not approved in this language.",
        130429: "WhatsApp is rate limiting this number right now.",
        368: "This sending number is temporarily blocked for policy violations.",
    }
    for code, sentence in cases.items():
        client = FakeClient(FakeResponse(400, {"error": {"code": code, "message": "x"}}))
        channel = WhatsAppChannel(client_factory=lambda c=client: c)
        result = await send_one(channel, person, reminder, occurrence)
        check(f"{code} fails", result.status == "failed", result.status)
        check(f"{code} explains itself", result.error == sentence, result.error)

    # An unmapped code must still produce something readable rather than a
    # traceback or an empty cell on the dashboard.
    client = FakeClient(FakeResponse(400, {"error": {"code": 999999, "message": "Nope"}}))
    channel = WhatsAppChannel(client_factory=lambda: client)
    result = await send_one(channel, person, reminder, occurrence)
    check("an unknown code still fails cleanly", result.status == "failed")
    check("and quotes what Meta said", "Nope" in (result.error or ""), result.error)

    # A 500 with an HTML body: json() raises, and the adapter must not.
    client = FakeClient(FakeResponse(500, None))
    channel = WhatsAppChannel(client_factory=lambda: client)
    result = await send_one(channel, person, reminder, occurrence)
    check("a non-JSON error body still fails cleanly", result.status == "failed")
    check("and names the status code", "500" in (result.error or ""), result.error)


async def test_adapter_never_raises():
    print("\n12. Nothing here may take the tick loop down")
    configure_whatsapp()
    person = amma()
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)

    import httpx

    client = FakeClient(raises=httpx.TimeoutException("too slow"))
    result = await send_one(
        WhatsAppChannel(client_factory=lambda: client), person, reminder, occurrence
    )
    check("a timeout becomes a failure", result.status == "failed", result.status)
    check("it says so plainly", "did not answer in time" in (result.error or ""))

    client = FakeClient(raises=RuntimeError("socket exploded"))
    result = await send_one(
        WhatsAppChannel(client_factory=lambda: client), person, reminder, occurrence
    )
    check("any other exception becomes a failure", result.status == "failed", result.status)
    check("it quotes the cause", "socket exploded" in (result.error or ""))

    # A reminder due in the same minute for somebody else must still go out,
    # which is only true if the exception never escaped.
    check("and the send returned rather than raised", result is not None)


# ---------------------------------------------------------------- 13. cost


async def test_cost_column():
    print("\n13. Cost is recorded, or left empty rather than invented")
    configure_whatsapp()
    person = amma()
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)

    client = FakeClient(FakeResponse(200, {"messages": [{"id": "wamid.X"}]}))
    result = await send_one(
        WhatsAppChannel(client_factory=lambda: client), person, reminder, occurrence
    )
    check("zero cost leaves the column empty", result.cost is None, str(result.cost))

    os.environ["WHATSAPP_COST_PER_MESSAGE"] = "0.75"
    get_settings.cache_clear()
    client = FakeClient(FakeResponse(200, {"messages": [{"id": "wamid.Y"}]}))
    result = await send_one(
        WhatsAppChannel(client_factory=lambda: client), person, reminder, occurrence
    )
    check("a configured cost is recorded", result.cost == 0.75, str(result.cost))
    os.environ.pop("WHATSAPP_COST_PER_MESSAGE", None)
    get_settings.cache_clear()


# ---------------------------------------------------------------- runner


async def main():
    print("=" * 70)
    print("WhatsApp channel — phase 4")
    print("=" * 70)

    test_number_normalisation()
    test_language_mapping()
    test_template_registry()
    test_template_choice()
    test_expiry_names_the_real_date()
    test_button_payloads()
    test_stop_words()
    test_webhook_signature()

    for test in (
        test_unconfigured_is_skipped_not_failed,
        test_no_number_is_skipped,
        test_successful_send,
        test_meta_errors_become_sentences,
        test_adapter_never_raises,
        test_cost_column,
    ):
        try:
            await test()
        except Exception as exc:  # noqa: BLE001
            import traceback

            RESULTS.append((test.__name__, False, f"{type(exc).__name__}: {exc}"))
            print(f"  ERROR  {test.__name__}")
            traceback.print_exc()

    unconfigure_whatsapp()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 70)
    print(f"{passed}/{total} checks passed")
    print("=" * 70)
    if passed != total:
        print("\nFailures:")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  - {name}: {detail}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
