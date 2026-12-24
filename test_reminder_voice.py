"""
Tests for the call channel — phase 3.

No carrier, no phone, no LiveKit server, no database. The LiveKit API client is
faked, so these exercise the decisions the adapter makes: what it dials, in
what order, what it says, and what it writes down when a call does not connect.

What they cannot prove: that a real phone rings. That needs a trunk, a number
and somebody to answer, and it is the one part of phase 3 nothing here can
stand in for.

Run:

    python test_reminder_voice.py

Exits non-zero if any check fails, so it is safe to wire into CI.
"""

import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:5432/none")
os.environ.setdefault("SECRET_KEY", "test-secret-not-used")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key-not-used")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from livekit.api.twirp_client import SipCallError  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.models.occurrence import Occurrence  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.reminder import Reminder  # noqa: E402
from app.services import message_builder  # noqa: E402
from app.services.channels import build_channels  # noqa: E402
from app.services.channels.voice import VoiceChannel, _http_url  # noqa: E402
from app.services.message_builder import build_spoken, spoken_language  # noqa: E402
from app.services.reminder_prompts import build_call_instructions  # noqa: E402

# ---------------------------------------------------------------- harness

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def configure_trunk(trunk_id="ST_test", number="+911600000000"):
    """
    Turn the call channel on, the way a real deployment does.

    Settings are cached with lru_cache, so the cache has to be cleared or the
    adapter keeps reading the unconfigured values from the first test.
    """
    os.environ["SIP_OUTBOUND_TRUNK_ID"] = trunk_id
    os.environ["SIP_FROM_NUMBER"] = number
    get_settings.cache_clear()
    return get_settings()


def unconfigure_trunk():
    os.environ.pop("SIP_OUTBOUND_TRUNK_ID", None)
    os.environ.pop("SIP_FROM_NUMBER", None)
    get_settings.cache_clear()


# ---------------------------------------------------------------- fakes


class FakeParticipant:
    def __init__(self, sip_call_id="SCL_abc123"):
        self.sip_call_id = sip_call_id
        self.participant_identity = "phone-test"


class FakeSip:
    def __init__(self, outcome):
        self._outcome = outcome
        self.requests = []

    async def create_sip_participant(self, request):
        self.requests.append(request)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        if self._outcome == "hang":
            # Never returns. Stands in for a LiveKit server that has stopped
            # answering: the adapter must give up on its own.
            await asyncio.sleep(3600)
        return self._outcome


class FakeDispatch:
    def __init__(self, fail=False):
        self._fail = fail
        self.requests = []

    async def create_dispatch(self, request):
        self.requests.append(request)
        if self._fail:
            raise RuntimeError("no worker registered for that agent name")
        return request


class FakeLiveKitAPI:
    """Records what the adapter asked LiveKit to do, and in what order."""

    def __init__(self, *, outcome=None, dispatch_fails=False):
        self.sip = FakeSip(outcome if outcome is not None else FakeParticipant())
        self.agent_dispatch = FakeDispatch(fail=dispatch_fails)
        self.closed = False
        self.order = []
        # Wrap the two calls so the ORDER they happen in can be asserted — the
        # agent must be dispatched before the phone rings.
        original_dispatch = self.agent_dispatch.create_dispatch
        original_dial = self.sip.create_sip_participant

        async def dispatch(request):
            self.order.append("dispatch")
            return await original_dispatch(request)

        async def dial(request):
            self.order.append("dial")
            return await original_dial(request)

        self.agent_dispatch.create_dispatch = dispatch
        self.sip.create_sip_participant = dial

    async def aclose(self):
        self.closed = True


def sip_error(code, phrase="Busy Here"):
    return SipCallError(
        "sip_error",
        f"call failed: {code}",
        status=500,
        metadata={"sip_status_code": str(code), "sip_status": phrase},
    )


# ---------------------------------------------------------------- fixtures


def amma(language="tamil", phone="+919840000000"):
    """The person the whole product exists for."""
    person = Person()
    person.id = uuid.uuid4()
    person.name = "Amma"
    person.phone = phone
    person.whatsapp = None
    person.email = None
    person.language = language
    person.timezone = "Asia/Kolkata"
    return person


def tablet_reminder(person, category="medicine", title="BP tablet", notes=None):
    reminder = Reminder()
    reminder.id = uuid.uuid4()
    reminder.agent_id = uuid.uuid4()
    reminder.person_id = person.id
    reminder.title = title
    reminder.category = category
    reminder.notes = notes
    reminder.timezone = "Asia/Kolkata"
    reminder.channel_ladder = ["call", "whatsapp", "email"]
    reminder.max_attempts = 3
    return reminder


def tonight(reminder, offset_days=None, attempt_no=0):
    occurrence = Occurrence()
    occurrence.id = uuid.uuid4()
    occurrence.reminder_id = reminder.id
    occurrence.due_at = datetime(2026, 11, 17, 15, 30, tzinfo=timezone.utc)
    occurrence.local_due_at = datetime(2026, 11, 17, 21, 0)
    occurrence.offset_days = offset_days
    occurrence.status = "claimed"
    occurrence.attempt_no = attempt_no
    occurrence.attempts_made = attempt_no
    occurrence.reminder = reminder
    return occurrence


async def place_call(channel, person, reminder, occurrence):
    message = message_builder.build(
        reminder=reminder, person=person, occurrence=occurrence, channel="call"
    )
    return await channel.send(
        person=person, reminder=reminder, occurrence=occurrence, message=message
    )


# ---------------------------------------------------------------- 1. wording


def test_spoken_wording():
    print("\n1. What the person actually hears")

    person = amma()
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)

    script = build_spoken(reminder=reminder, person=person, occurrence=occurrence)
    check("Tamil is chosen for a Tamil speaker", script.language == "tamil")
    check(
        "the opening line is Tamil, not English",
        "எடுக்கற நேரம்" in script.opening,
        script.opening,
    )
    check("the person's name opens the sentence", script.opening.startswith("Amma"))
    check(
        "the confirmation is Tamil too",
        "நன்றி" in script.confirm_done,
        script.confirm_done,
    )

    # A bill is paid, not taken. In English both are "your X is due"; in Tamil
    # the verb changes, and getting it wrong is what makes a call sound fake.
    bill = tablet_reminder(person, category="bill", title="கரண்ட் பில்")
    bill_script = build_spoken(
        reminder=bill, person=person, occurrence=tonight(bill)
    )
    check(
        "a bill uses the pay verb, not the take verb",
        "கட்ட" in bill_script.opening and "எடுக்கற" not in bill_script.opening,
        bill_script.opening,
    )

    english = amma(language="english")
    en_script = build_spoken(
        reminder=tablet_reminder(english),
        person=english,
        occurrence=tonight(tablet_reminder(english)),
    )
    check(
        "English speakers get English",
        en_script.language == "english" and "time to take" in en_script.opening,
        en_script.opening,
    )

    hindi = amma(language="hindi")
    hi_script = build_spoken(
        reminder=tablet_reminder(hindi),
        person=hindi,
        occurrence=tonight(tablet_reminder(hindi)),
    )
    check(
        "an unsupported language falls back to English rather than failing",
        hi_script.language == "english",
    )

    # An expiry is a warning, not a thing to do tonight.
    passport = tablet_reminder(person, category="document", title="பாஸ்போர்ட்")
    expiry = build_spoken(
        reminder=passport, person=person, occurrence=tonight(passport, offset_days=270)
    )
    check(
        "an expiry speaks as a renewal, not as 'time to take'",
        "புதுப்பிக்க" in expiry.opening,
        expiry.opening,
    )

    notes_script = build_spoken(
        reminder=tablet_reminder(person, notes="Two tablets after food"),
        person=person,
        occurrence=occurrence,
    )
    check(
        "the setter's note reaches the agent as a fact",
        "Two tablets after food" in notes_script.facts,
    )


def test_call_message_is_not_the_email():
    print("\n2. A call is composed for the ear, not the eye")

    person = amma(language="english")
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)

    call = message_builder.build(
        reminder=reminder, person=person, occurrence=occurrence, channel="call"
    )
    email = message_builder.build(
        reminder=reminder, person=person, occurrence=occurrence, channel="email"
    )

    check("the email carries a link to close the reminder", "http" in email.body)
    check("the call carries no link", "http" not in call.body, call.body)
    check("the call has no '---' separator read aloud", "---" not in call.body)
    check(
        "the call body is the spoken sentence",
        call.body
        == build_spoken(
            reminder=reminder, person=person, occurrence=occurrence
        ).opening,
    )
    check(
        "the delivery log says it was a call",
        call.subject.startswith("Call:"),
        call.subject,
    )


def test_prompt_forbids_the_dangerous_things():
    print("\n3. The prompt rules that matter")

    person = amma()
    reminder = tablet_reminder(person)
    script = build_spoken(
        reminder=reminder, person=person, occurrence=tonight(reminder)
    )
    prompt = build_call_instructions(script)

    check("the prompt names the language to speak", "SPEAK ONLY TAMIL" in prompt)
    check("the opening line is given verbatim", script.opening in prompt)
    check("the confirmations are given verbatim", script.confirm_done in prompt)
    check(
        "it forbids marking done on a guess",
        "Never call" in prompt and "guess" in prompt,
    )
    check("it forbids medical advice", "medical advice" in prompt)
    check("it forbids claiming to be a person", "Never claim to be a person" in prompt)
    check("it tells the agent what to do with voicemail", "voicemail" in prompt)
    check("the facts are included", script.facts in prompt)
    check(
        "it is short enough not to crowd the conversation",
        len(prompt) < 4000,
        f"{len(prompt)} chars",
    )
    check(
        "it forbids thinking out loud",
        "Never think out loud" in prompt,
    )


def test_language_codes_are_understood():
    """
    A person stored as "ta" must be rung in Tamil, not quietly in English.

    The model documents this column as "en"/"ta", the API default used to be
    "en", and the dashboard writes "tamil" — so both spellings exist in real
    databases and both have to reach the right voice.
    """
    print("\n3b. Either spelling of the language")

    for code, full in (
        ("ta", "tamil"),
        ("te", "telugu"),
        ("kn", "kannada"),
        ("ml", "malayalam"),
        ("en", "english"),
    ):
        check(f"{code!r} is understood as {full}", spoken_language(code) == full)

    for full in ("tamil", "telugu", "kannada", "malayalam", "english"):
        check(f"{full!r} still works", spoken_language(full) == full)

    check("case and spaces do not matter", spoken_language("  TA ") == "tamil")
    check("an unknown language falls back to English", spoken_language("xx") == "english")
    check("a missing language falls back to English", spoken_language(None) == "english")

    # The whole point: the call that comes out is actually in Tamil.
    person = amma(language="ta")
    reminder = tablet_reminder(person)
    script = build_spoken(
        reminder=reminder, person=person, occurrence=tonight(reminder)
    )
    check("a 'ta' person gets a Tamil script", script.language == "tamil")
    check(
        "and a Tamil opening line, not an English one",
        "எடுக்கற நேரம்" in script.opening,
        script.opening,
    )
    check(
        "and the prompt tells the model to speak Tamil",
        "SPEAK ONLY TAMIL" in build_call_instructions(script),
    )


# ---------------------------------------------------------------- 4. dialling


async def test_unconfigured_is_not_a_failure():
    print("\n4. No trunk yet — the state the platform is in today")

    unconfigure_trunk()
    channel = VoiceChannel(api_factory=lambda: FakeLiveKitAPI())
    person = amma()
    reminder = tablet_reminder(person)

    check("the channel reports itself unconfigured", not channel.is_configured())

    result = await place_call(channel, person, reminder, tonight(reminder))
    check("the attempt is skipped, not failed", result.status == "skipped", result.status)
    check("it is not recorded as sent", not result.ok)
    check(
        "the reason names the setting to fix",
        "SIP_OUTBOUND_TRUNK_ID" in (result.error or ""),
        result.error,
    )

    # The whole point of the stub interface: the ladder still works.
    channels = build_channels()
    check(
        "the registry still exposes a call channel",
        channels["call"].provider == "livekit-sip",
    )
    # A fake mailbox, set here. This check used to pass only because it read
    # the real SMTP login from .env; tests no longer see that file.
    os.environ["SMTP_HOST"] = "smtp.test.invalid"
    os.environ["SMTP_FROM"] = "reminders@test.invalid"
    get_settings.cache_clear()
    check("email is still the working rung", channels["email"].is_configured())
    os.environ.pop("SMTP_HOST", None)
    os.environ.pop("SMTP_FROM", None)
    get_settings.cache_clear()


async def test_answered_call():
    print("\n5. The phone is answered")

    configure_trunk()
    api = FakeLiveKitAPI(outcome=FakeParticipant(sip_call_id="SCL_999"))
    channel = VoiceChannel(api_factory=lambda: api)

    person = amma()
    reminder = tablet_reminder(person)
    occurrence = tonight(reminder)

    result = await place_call(channel, person, reminder, occurrence)

    check("the call counts as sent", result.status == "sent", result.error or "")
    check("the number dialled is recorded", result.recipient == person.phone)
    check(
        "the carrier's call id is kept for the bill",
        result.provider_message_id == "SCL_999",
    )
    check("cost is left empty, not invented", result.cost is None)
    check("the client was closed", api.closed)

    check(
        "the agent is dispatched BEFORE the phone rings",
        api.order == ["dispatch", "dial"],
        str(api.order),
    )

    dispatch = api.agent_dispatch.requests[0]
    check(
        "dispatch asks for the reminder worker by name",
        dispatch.agent_name == get_settings().CALL_AGENT_NAME,
        dispatch.agent_name,
    )
    check(
        "the room is unique to this occurrence and attempt",
        dispatch.room == f"nudge-{occurrence.id}-{occurrence.attempt_no}",
        dispatch.room,
    )

    import json

    metadata = json.loads(dispatch.metadata)
    check("metadata marks this as a reminder call", metadata["kind"] == "reminder_call")
    check(
        "metadata carries the occurrence the agent must close",
        metadata["occurrence_id"] == str(occurrence.id),
    )
    check("metadata carries the Tamil opening line", "எடுக்கற நேரம்" in metadata["opening"])
    check("metadata carries the language", metadata["language"] == "tamil")
    check(
        "metadata carries both confirmations",
        metadata["confirm_done"] and metadata["confirm_snooze"],
    )

    dial = api.sip.requests[0]
    check("the dial uses the configured trunk", dial.sip_trunk_id == "ST_test")
    check("the dial goes to the person's phone", dial.sip_call_to == person.phone)
    check("the caller id is the configured number", dial.sip_number == "+911600000000")
    check("the dial joins the dispatched room", dial.room_name == dispatch.room)
    check(
        "it waits for a human before reporting success",
        dial.wait_until_answered is True,
    )
    check(
        "the ring timeout is set",
        dial.ringing_timeout.seconds == get_settings().CALL_RINGING_TIMEOUT_SECONDS,
    )
    check(
        "a hard call-duration ceiling is set",
        dial.max_call_duration.seconds == get_settings().CALL_MAX_DURATION_SECONDS,
    )
    check("no dialtone is played at a reminder", dial.play_dialtone is False)


async def test_second_attempt_gets_its_own_room():
    print("\n6. A second attempt is a second call")

    configure_trunk()
    api = FakeLiveKitAPI()
    channel = VoiceChannel(api_factory=lambda: api)

    person = amma()
    reminder = tablet_reminder(person)
    first = tonight(reminder, attempt_no=0)
    second = tonight(reminder, attempt_no=1)
    second.id = first.id  # same occurrence, later attempt

    await place_call(channel, person, reminder, first)
    await place_call(channel, person, reminder, second)

    rooms = [r.room for r in api.agent_dispatch.requests]
    check("the two attempts use different rooms", rooms[0] != rooms[1], str(rooms))


async def test_calls_that_do_not_connect():
    print("\n7. The phone does not answer")

    configure_trunk()
    person = amma()
    reminder = tablet_reminder(person)

    cases = [
        (486, "busy", "The line was busy."),
        (408, "ring-out", "The phone rang and nobody answered."),
        (480, "switched off", "switched off"),
        (404, "wrong number", "does not exist"),
        (503, "trunk broken", "trunk"),
        (603, "declined", "declined"),
    ]
    for code, label, fragment in cases:
        api = FakeLiveKitAPI(outcome=sip_error(code))
        channel = VoiceChannel(api_factory=lambda api=api: api)
        result = await place_call(channel, person, reminder, tonight(reminder))
        check(
            f"SIP {code} ({label}) is a failure, not a send",
            result.status == "failed",
            result.status,
        )
        check(
            f"SIP {code} explains itself in plain words",
            fragment.lower() in (result.error or "").lower(),
            result.error,
        )

    # An unmapped code must still produce a sentence rather than a KeyError.
    api = FakeLiveKitAPI(outcome=sip_error(599, "Nonsense"))
    channel = VoiceChannel(api_factory=lambda: api)
    result = await place_call(channel, person, reminder, tonight(reminder))
    check(
        "an unknown SIP code still reads as a sentence",
        result.status == "failed" and "599" in (result.error or ""),
        result.error,
    )


async def test_no_agent_means_no_call():
    print("\n8. No worker to talk — do not ring the phone at all")

    configure_trunk()
    api = FakeLiveKitAPI(dispatch_fails=True)
    channel = VoiceChannel(api_factory=lambda: api)
    person = amma()
    reminder = tablet_reminder(person)

    result = await place_call(channel, person, reminder, tonight(reminder))

    check("the attempt fails", result.status == "failed")
    check(
        "the phone was never dialled",
        api.sip.requests == [],
        f"{len(api.sip.requests)} dials",
    )
    check(
        "the reason says no call was placed",
        "No call was placed" in (result.error or ""),
        result.error,
    )
    check("the client was still closed", api.closed)


async def test_a_stuck_call_does_not_hold_up_the_tick():
    print("\n9. LiveKit stops answering")

    configure_trunk()
    os.environ["CALL_PLACE_TIMEOUT_SECONDS"] = "1"
    get_settings.cache_clear()

    api = FakeLiveKitAPI(outcome="hang")
    channel = VoiceChannel(api_factory=lambda: api)
    person = amma()
    reminder = tablet_reminder(person)

    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await place_call(channel, person, reminder, tonight(reminder))
    elapsed = loop.time() - started

    check("it gives up rather than hanging", result.status == "failed")
    check("it gives up inside the timeout", elapsed < 3, f"{elapsed:.1f}s")
    check(
        "the reason says it stopped waiting",
        "waiting" in (result.error or "").lower(),
        result.error,
    )

    os.environ.pop("CALL_PLACE_TIMEOUT_SECONDS", None)
    get_settings.cache_clear()


async def test_adapter_never_raises():
    print("\n10. The adapter contract: never take the tick down")

    configure_trunk()
    person = amma()
    reminder = tablet_reminder(person)

    class Exploding:
        async def create_sip_participant(self, request):
            raise ValueError("something nobody predicted")

    api = FakeLiveKitAPI()
    api.sip = Exploding()
    channel = VoiceChannel(api_factory=lambda: api)

    try:
        result = await place_call(channel, person, reminder, tonight(reminder))
        raised = False
    except Exception as exc:  # noqa: BLE001
        result = None
        raised = True
        detail = f"{type(exc).__name__}: {exc}"

    check("an unexpected error does not escape the adapter", not raised,
          "" if not raised else detail)
    if result is not None:
        check("it becomes a failed result", result.status == "failed")
        check(
            "the error type is kept, because the fix depends on it",
            "ValueError" in (result.error or ""),
            result.error,
        )

    # A person with no phone number is the engine's business, but the adapter
    # must not dial an empty string if it is ever asked to.
    api2 = FakeLiveKitAPI()
    channel2 = VoiceChannel(api_factory=lambda: api2)
    no_phone = amma(phone=None)
    result = await place_call(
        channel2, no_phone, tablet_reminder(no_phone), tonight(tablet_reminder(no_phone))
    )
    check("no phone number is skipped, not dialled", result.status == "skipped")
    check("nothing was dialled", api2.sip.requests == [])


# ---------------------------------------------------------------- 11. money


def test_call_cost():
    print("\n11. What the call cost")

    from app.services.call_accounting import call_cost

    os.environ["CALL_COST_PER_MINUTE"] = "0"
    get_settings.cache_clear()
    check("no rate configured leaves the column empty", call_cost(90) is None)

    os.environ["CALL_COST_PER_MINUTE"] = "0.50"
    get_settings.cache_clear()
    check("a 15-second call bills one minute", call_cost(15) == 0.50, str(call_cost(15)))
    check("a 61-second call bills two minutes", call_cost(61) == 1.00, str(call_cost(61)))
    check("a 120-second call bills two minutes", call_cost(120) == 1.00, str(call_cost(120)))
    check("a zero-length call still bills a minute", call_cost(0) == 0.50)

    os.environ["CALL_COST_PER_MINUTE"] = "0"
    get_settings.cache_clear()


def test_url_conversion():
    print("\n12. The websocket/http trap")

    check("ws becomes http", _http_url("ws://livekit:7880") == "http://livekit:7880")
    check("wss becomes https", _http_url("wss://lk.example.com") == "https://lk.example.com")
    check("http is left alone", _http_url("http://x:7880") == "http://x:7880")
    check("https is left alone", _http_url("https://x") == "https://x")


# ---------------------------------------------------------------- main


async def main():
    print("=" * 70)
    print("Reminder call channel — phase 3")
    print("=" * 70)

    test_spoken_wording()
    test_call_message_is_not_the_email()
    test_prompt_forbids_the_dangerous_things()
    test_language_codes_are_understood()

    for test in (
        test_unconfigured_is_not_a_failure,
        test_answered_call,
        test_second_attempt_gets_its_own_room,
        test_calls_that_do_not_connect,
        test_no_agent_means_no_call,
        test_a_stuck_call_does_not_hold_up_the_tick,
        test_adapter_never_raises,
    ):
        try:
            await test()
        except Exception as exc:  # noqa: BLE001
            import traceback

            RESULTS.append((test.__name__, False, f"{type(exc).__name__}: {exc}"))
            print(f"  ERROR  {test.__name__}")
            traceback.print_exc()

    test_call_cost()
    test_url_conversion()

    unconfigure_trunk()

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
