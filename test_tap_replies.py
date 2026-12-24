"""
Tests for the WhatsApp replies sent after a tap.

No Meta account, no database, no network. The HTTP client is faked, and the
webhook's database lookups are swapped for recorders, so these exercise the
decisions: what the owner may save, what gets sent for each answer, and that a
reply never goes out when the tap did nothing.

What they cannot prove: that Meta delivers the reply. That needs a real tap
arriving at a public webhook.

Run:

    python test_tap_replies.py

Exits non-zero if any check fails.
"""

import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:5432/none")
os.environ.setdefault("SECRET_KEY", "test-secret-not-used")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key-not-used")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import HTTPException  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.routes import whatsapp as webhook  # noqa: E402
from app.routes.reminders import _checked_voice_config  # noqa: E402
from app.services import tap_replies  # noqa: E402
from app.services.tap_replies import (  # noqa: E402
    DEFAULT_REPLIES,
    friendly_time,
    read_tap_replies,
    render,
    send_reply,
    validate_tap_replies,
)
from app.services.whatsapp_templates import button_payload  # noqa: E402

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def raises(fn, *args):
    try:
        fn(*args)
    except (ValueError, HTTPException) as exc:
        return getattr(exc, "detail", None) or str(exc)
    return None


def configure_whatsapp():
    os.environ["WHATSAPP_PHONE_NUMBER_ID"] = "123456"
    os.environ["WHATSAPP_ACCESS_TOKEN"] = "EAA-test-token"
    get_settings.cache_clear()


def unconfigure_whatsapp():
    os.environ.pop("WHATSAPP_PHONE_NUMBER_ID", None)
    os.environ.pop("WHATSAPP_ACCESS_TOKEN", None)
    get_settings.cache_clear()


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, response=None, raises=None):
        self.response = response or FakeResponse(200, {"messages": [{"id": "wamid.R"}]})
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


# ---------------------------------------------------------------- saving


def test_validation():
    print("\n1. What the owner may save")
    cleaned = validate_tap_replies({"done": "  Well done   {name}!  "})
    check("spaces are tidied", cleaned["done"] == "Well done {name}!", cleaned["done"])
    check("a reply not sent keeps the built-in wording", cleaned["snooze"] == DEFAULT_REPLIES["snooze"])

    cleaned = validate_tap_replies({"other": ""})
    check("an empty reply is kept empty (means: send nothing)", cleaned["other"] == "")

    problem = raises(validate_tap_replies, {"done": "See you at {time}"})
    check("{time} is refused after Done", problem and "{time}" in problem, problem)
    check("the refusal says what can be used", problem and "{name}" in problem and "{reminder}" in problem)

    check("{time} is allowed after Remind me later",
          raises(validate_tap_replies, {"snooze": "Again at {time}"}) is None)
    check("a made-up blank is refused", raises(validate_tap_replies, {"done": "Hi {nmae}"}) is not None)
    check("too long is refused", raises(validate_tap_replies, {"done": "x" * 501}) is not None)
    check("an unknown answer is refused", raises(validate_tap_replies, {"maybe": "hi"}) is not None)
    check("a single value instead of a set is refused", raises(validate_tap_replies, "hello") is not None)

    # Through the same check the agent PATCH route uses.
    problem = raises(_checked_voice_config, {"tap_replies": {"stop": "Bye {reminder}"}})
    check("the save route refuses it with a sentence", problem and "{reminder}" in problem, problem)
    kept = _checked_voice_config({"voice": "anushka", "tap_replies": {"done": "Ok"}})
    check("the voice is left as it was", kept["voice"] == "anushka")
    check("the reply is stored cleaned", kept["tap_replies"]["done"] == "Ok")


def test_reading():
    print("\n2. What is used when a tap arrives")
    check("nothing saved means the built-in replies", read_tap_replies(None) == DEFAULT_REPLIES)
    check("no tap_replies key means the built-in replies", read_tap_replies({"voice": "x"}) == DEFAULT_REPLIES)
    replies = read_tap_replies({"tap_replies": {"done": "", "snooze": "Later {nope}"}})
    check("an empty saved reply stays empty", replies["done"] == "")
    check("a broken saved reply falls back, never fails", replies["snooze"] == DEFAULT_REPLIES["snooze"])


def test_rendering():
    print("\n3. Filling the blanks")
    text = render("Thank you, {name}. {reminder} is done", name="Amma", reminder="BP tablet")
    check("blanks are filled", text == "Thank you, Amma. BP tablet is done", text)
    check("an empty reply sends nothing", render("   ", name="Amma") is None)
    text = render("Thank you, {name}.", name="")
    check("a blank with no value leaves no stray comma or space", text == "Thank you.", text)
    when = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)
    check("time is shown where the person is", friendly_time(when, "Asia/Kolkata") == "9:30 pm",
          friendly_time(when, "Asia/Kolkata"))
    midnight = datetime(2026, 12, 14, 18, 30, tzinfo=timezone.utc)
    check("midnight reads 12:00 am", friendly_time(midnight, "Asia/Kolkata") == "12:00 am")
    check("a bad timezone does not fail", friendly_time(when, "Not/AZone") != "")
    check("no time means no text", friendly_time(None, "Asia/Kolkata") == "")


# ---------------------------------------------------------------- sending


async def test_sending():
    print("\n4. What goes to Meta")
    configure_whatsapp()
    agent = Agent(name="Amma's reminders", voice_config={"tap_replies": {"done": "Well done {name} ✅"}})

    client = FakeClient()
    sent = await send_reply(agent, "919840000000", "done", name="Amma", reminder="BP tablet",
                            client_factory=lambda: client)
    check("the reply is sent", sent is True)
    body = client.calls[0]["json"] if client.calls else {}
    check("it is plain text, not a template", body.get("type") == "text", body.get("type"))
    check("it goes to the number that tapped", body.get("to") == "919840000000")
    check("it carries the owner's words, filled in",
          body.get("text", {}).get("body") == "Well done Amma ✅", body.get("text"))

    client = FakeClient()
    agent.voice_config = {"tap_replies": {"done": ""}}
    sent = await send_reply(agent, "919840000000", "done", name="Amma", client_factory=lambda: client)
    check("an empty reply sends nothing", sent is False and not client.calls)

    client = FakeClient(FakeResponse(400, {"error": {"code": 131047, "message": "window closed"}}))
    sent = await send_reply(Agent(name="a", voice_config={}), "919840000000", "snooze",
                            client_factory=lambda: client)
    check("a refusal from Meta is reported, not raised", sent is False and len(client.calls) == 1)

    client = FakeClient(raises=RuntimeError("network down"))
    sent = await send_reply(Agent(name="a", voice_config={}), "919840000000", "stop",
                            client_factory=lambda: client)
    check("a network failure is reported, not raised", sent is False)

    check("no number, no reply", await send_reply(agent, None, "done") is False)
    check("no agent, no reply", await send_reply(None, "919840000000", "done") is False)

    unconfigure_whatsapp()
    client = FakeClient()
    sent = await send_reply(Agent(name="a", voice_config={}), "919840000000", "done",
                            client_factory=lambda: client)
    check("with no WhatsApp set up, nothing is posted", sent is False and not client.calls)


# ---------------------------------------------------------------- the webhook


class FakeEngine:
    def __init__(self, done_changes=True, snooze_until=None):
        self.done_changes = done_changes
        self.snooze_until = snooze_until

    async def mark_done(self, _occurrence_id, *, channel):
        return self.done_changes

    async def snooze(self, _occurrence_id, *, channel):
        return self.snooze_until


async def test_webhook_replies_only_when_the_tap_did_something():
    print("\n5. The webhook replies only when the tap changed something")
    calls = []

    async def record(occurrence_id, wa_id, action, *, db, until=None):
        calls.append((action, wa_id, until))

    original = webhook._reply_for_occurrence
    webhook._reply_for_occurrence = record
    try:
        occurrence_id = uuid.uuid4()

        def tap(action):
            return {"button": {"payload": button_payload(action, occurrence_id)}}

        await webhook._handle_button(tap("done"), "919840000000", db=None, engine=FakeEngine(True))
        check("Done that closed the reminder gets the done reply",
              calls and calls[-1][:2] == ("done", "919840000000"), calls)

        calls.clear()
        await webhook._handle_button(tap("done"), "919840000000", db=None, engine=FakeEngine(False))
        check("Done on an already-closed reminder gets no reply", not calls, calls)

        until = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)
        calls.clear()
        await webhook._handle_button(tap("snooze"), "919840000000", db=None,
                                     engine=FakeEngine(snooze_until=until))
        check("a snooze gets the snooze reply with its time",
              calls and calls[-1] == ("snooze", "919840000000", until), calls)

        calls.clear()
        await webhook._handle_button(tap("snooze"), "919840000000", db=None,
                                     engine=FakeEngine(snooze_until=None))
        check("a snooze that did nothing gets no reply", not calls, calls)
    finally:
        webhook._reply_for_occurrence = original


async def main():
    print("=" * 70)
    print("WhatsApp replies after a tap")
    print("=" * 70)

    test_validation()
    test_reading()
    test_rendering()
    for test in (test_sending, test_webhook_replies_only_when_the_tap_did_something):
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
