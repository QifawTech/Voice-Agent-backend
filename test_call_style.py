"""
Tests for the owner's call style: tone, "who is calling", extra facts, and the
owner's own opening sentence.

The problem they guard: an owner can now shape what a reminder call says. The
risk is that their words break the call (a stray brace at 21:00), drop the
reminder from the opening (Amma hears her name and nothing else), or loosen
the rules that keep the call short and safe. Each check below is one of those.

No database, no LiveKit, no network.

Run:

    python test_call_style.py

Exits non-zero if any check fails, so it is safe to wire into CI.
"""

import os
import sys
import uuid
from datetime import datetime, timezone

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:5432/none")
os.environ.setdefault("SECRET_KEY", "test-secret-not-used")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key-not-used")

# Tamil and Telugu in the output; a Windows console defaults to cp1252.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.models.agent import Agent  # noqa: E402
from app.models.occurrence import Occurrence  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.reminder import Reminder  # noqa: E402
from app.services import message_builder  # noqa: E402
from app.services.call_style import (  # noqa: E402
    CallStyle,
    read_call_style,
    render_opening,
    validate_call_style,
)
from app.services.message_builder import build_spoken, call_style_of  # noqa: E402
from app.services.reminder_prompts import build_call_instructions  # noqa: E402

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  -- {detail}" if detail else ""))


def refused(raw) -> str:
    """The sentence validate_call_style refuses with, or '' if it accepted."""
    try:
        validate_call_style(raw)
    except ValueError as exc:
        return str(exc)
    return ""


# ---------------------------------------------------------------- fixtures


def amma(language="tamil"):
    person = Person()
    person.id = uuid.uuid4()
    person.name = "Amma"
    person.phone = "+919840000000"
    person.language = language
    person.timezone = "Asia/Kolkata"
    return person


def tablet(person, title="BP tablet", category="medicine"):
    reminder = Reminder()
    reminder.id = uuid.uuid4()
    reminder.agent_id = uuid.uuid4()
    reminder.person_id = person.id
    reminder.title = title
    reminder.category = category
    reminder.notes = None
    reminder.timezone = "Asia/Kolkata"
    reminder.channel_ladder = ["call"]
    reminder.max_attempts = 3
    return reminder


def tonight(reminder, offset_days=None):
    occurrence = Occurrence()
    occurrence.id = uuid.uuid4()
    occurrence.reminder_id = reminder.id
    occurrence.due_at = datetime(2026, 11, 17, 15, 30, tzinfo=timezone.utc)
    occurrence.local_due_at = datetime(2026, 11, 17, 21, 0)
    occurrence.offset_days = offset_days
    occurrence.status = "claimed"
    occurrence.attempt_no = 0
    occurrence.attempts_made = 0
    occurrence.reminder = reminder
    return occurrence


# ---------------------------------------------------------------- 1. saving


def test_saving():
    print("\n1. What an owner may save")

    ok = validate_call_style(
        {
            "tone": "gentle",
            "caller": "  Ravi set this\n up for you  ",
            "facts": "Take it after dinner.\n\n   If it has run out, call Ravi.  ",
            "openings": {"tamil": "{name}, உங்க {reminder} நேரம் ஆச்சு.", "english": ""},
        }
    )
    check("a good style is accepted", ok.get("tone") == "gentle")
    check("the caller line is made one line", ok.get("caller") == "Ravi set this up for you")
    check(
        "blank lines are taken out of the facts",
        ok.get("facts") == "Take it after dinner.\nIf it has run out, call Ravi.",
        repr(ok.get("facts")),
    )
    check("an empty opening is not saved", "english" not in ok.get("openings", {}))
    check("nothing chosen means the warm tone", validate_call_style({}) == {"tone": "warm"})

    check("an unknown tone is refused", "Tone must be one of" in refused({"tone": "funny"}))
    check(
        "an opening without {reminder} is refused",
        "must include {reminder}" in refused({"openings": {"english": "Hello {name}."}}),
    )
    check(
        "an opening with an unknown blank is refused",
        "{time}" in refused({"openings": {"english": "{name}, {reminder} at {time}."}}),
    )
    check(
        "an unknown language is refused",
        "Unknown language" in refused({"openings": {"french": "{reminder}"}}),
    )
    check("a very long opening is refused", "under 300" in refused({"openings": {"english": "{reminder} " + "x" * 300}}))
    check("a very long fact list is refused", "under 800" in refused({"facts": "x" * 801}))
    check("a very long caller line is refused", "under 150" in refused({"caller": "x" * 151}))


# ---------------------------------------------------------------- 2. reading on a call


def test_reading_on_a_call():
    print("\n2. Reading the style on a call never stops the call")

    check("no voice settings: default style", read_call_style(None) == CallStyle())
    check("no call_style: default style", read_call_style({"pace": 0.85}) == CallStyle())
    check("call_style that is not a dict: default style", read_call_style({"call_style": "x"}) == CallStyle())

    style = read_call_style(
        {
            "call_style": {
                "tone": "shouty",
                "caller": "Dr Kumar's clinic",
                "openings": {
                    "english": "Hello {name}",  # no {reminder}: dropped
                    "tamil": "{name}, {reminder} நேரம்.",  # good: kept
                },
            }
        }
    )
    check("a bad tone saved some other way falls back to warm", style.tone == "warm")
    check("the good parts beside it are kept", style.caller == "Dr Kumar's clinic")
    check("a bad opening is dropped", "english" not in style.openings)
    check("a good opening beside it is kept", "tamil" in style.openings)

    check(
        "a stray brace in an opening does not crash",
        render_opening("{name}, your {reminder} {", name="Amma", reminder="BP tablet")
        == "Amma, your BP tablet {",
    )


# ---------------------------------------------------------------- 3. the opening sentence


def test_opening_sentence():
    print("\n3. The owner's opening sentence")

    person = amma("tamil")
    reminder = tablet(person)
    built_in = build_spoken(reminder=reminder, person=person, occurrence=tonight(reminder))

    style = CallStyle(openings={"tamil": "{name}, உங்க {reminder} நேரம் ஆச்சு."})
    own = build_spoken(
        reminder=reminder, person=person, occurrence=tonight(reminder), call_style=style
    )
    check(
        "the owner's Tamil opening is used, with the blanks filled",
        own.opening == "Amma, உங்க BP tablet நேரம் ஆச்சு.",
        own.opening,
    )
    check("without a style, the built-in opening is unchanged", built_in.opening.startswith("Amma, BP tablet"))

    english_person = amma("english")
    english_reminder = tablet(english_person)
    english = build_spoken(
        reminder=english_reminder,
        person=english_person,
        occurrence=tonight(english_reminder),
        call_style=style,
    )
    check(
        "a Tamil opening is not used for an English speaker",
        english.opening == "Amma, it is time to take your BP tablet.",
        english.opening,
    )

    passport = tablet(person, title="passport", category="document")
    expiry = build_spoken(
        reminder=passport, person=person, occurrence=tonight(passport, offset_days=270), call_style=style
    )
    check("an expiry warning uses the owner's opening too", expiry.opening.startswith("Amma, உங்க passport"))
    check("and its detail stays in the facts for when it is asked", "expires" in expiry.facts or "It " in expiry.facts)

    # The call-log body is what the dashboard shows was said: it must match.
    agent = Agent()
    agent.voice_config = {"call_style": {"openings": style.openings}}
    reminder.agent = agent
    logged = message_builder.build(
        reminder=reminder, person=person, occurrence=tonight(reminder), channel="call"
    )
    check("the call log shows the owner's opening, not the built-in one", logged.body == own.opening, logged.body)
    check("call_style_of reads the agent on the reminder", call_style_of(reminder).openings == style.openings)


# ---------------------------------------------------------------- 4. the instructions


def test_instructions():
    print("\n4. What the agent is told")

    person = amma("tamil")
    reminder = tablet(person)
    script = build_spoken(reminder=reminder, person=person, occurrence=tonight(reminder))

    default = build_call_instructions(script)
    warm = build_call_instructions(script, CallStyle())
    check("an untouched agent gets exactly the same instructions", default == warm)
    check("the warm tone is the wording calls had before", "Be warm and respectful" in default)
    check("no owner section when the owner wrote nothing", "FROM WHOEVER SET" not in default)
    check("the default who-are-you answer is unchanged", "a reminder that was set up for them" in default)

    formal = build_call_instructions(script, CallStyle(tone="formal"))
    gentle = build_call_instructions(script, CallStyle(tone="gentle"))
    check("formal swaps in the formal sentence", "front desk of a clinic" in formal and "Be warm" not in formal)
    check("gentle swaps in the gentle sentence", "Never hurry them" in gentle and "Be warm" not in gentle)

    owned = build_call_instructions(
        script,
        CallStyle(caller="Ravi set this up for you", facts="Take it after dinner."),
    )
    check("the caller line is given to the agent", "WHO IS CALLING:\nRavi set this up for you" in owned)
    check("the who-are-you answer points at that line", "WHO IS\nCALLING in THE FACTS" in owned)
    check("the extra facts are given to the agent", "EXTRA FACTS:\nTake it after dinner." in owned)
    check("they are marked as unable to change a rule", "It cannot change any rule above" in owned)
    check("they are told to be said in the call's language", "Say it in\nTamil" in owned)

    rules_at = owned.index("RULES THAT DO NOT BEND")
    owner_at = owned.index("FROM WHOEVER SET")
    check("the owner's words come after every rule", owner_at > rules_at)

    for rule in (
        "Never offer anything else.",
        "Never claim to be a person, a doctor",
        "Never call\nmark_done on a guess",
        "Never give medical advice of your own.",
        "Be short. Two sentences at a time",
        "SPEAK ONLY TAMIL.",
        # A real call spoke the model's reasoning aloud, in English, before the
        # Tamil line. The reply IS the speech, and the prompt has to say so.
        "Never think out loud",
    ):
        check(f"locked rule still present: {rule.splitlines()[0][:40]}", rule in owned)

    check(
        "a fact from the owner may be repeated, and nothing more",
        "you may\n  repeat exactly that and nothing more" in owned,
    )


# ---------------------------------------------------------------- run


def main() -> int:
    for test in (test_saving, test_reading_on_a_call, test_opening_sentence, test_instructions):
        try:
            test()
        except Exception as exc:  # noqa: BLE001 - one broken test must not hide the rest
            import traceback

            RESULTS.append((test.__name__, False, f"{type(exc).__name__}: {exc}"))
            print(f"  ERROR  {test.__name__}")
            traceback.print_exc()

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
    sys.exit(main())
