"""
Voice Agent Platform — How a reminder call sounds, as the owner chose it.

The problem: every reminder agent sounded the same. A clinic phoning patients
and a son phoning his mother got the same tone, the same opening sentence and
the same answer to "who is this?". The owner had no way to say "be formal",
"call her Amma and say it my way", or "if she asks, it is after dinner".

The obvious fix, an empty box where the owner writes the whole prompt, is the
dangerous one. The fixed prompt in reminder_prompts.py is mostly a list of
things the agent must never do: chat, give medical advice, pretend to be a
doctor, mark a reminder done on a guess. An owner who writes "chat warmly and
ask about her day" would undo the thing that gets Amma's tablet taken.

So the owner gets four choices, and the rules stay locked:

  tone      warm | formal | gentle. Each is one sentence we wrote and tested.
  caller    one line the agent says if asked who is calling.
  facts     extra things the agent may repeat if asked, and add nothing to.
  openings  the first sentence, per language, with {name} and {reminder}
            blanks. Empty means the built-in wording.

Stored on the agent, in voice_config["call_style"], beside the voice and the
speed. Both the test call and the real call already carry voice_config to the
call worker, so there is one place to save and nothing to keep in step.

Two readers, on purpose:

  validate_call_style  strict. Used when the owner saves. A bad value is
                       refused with a sentence the dashboard can show.
  read_call_style      forgiving. Used on a call. A bad value saved some
                       other way is dropped, never allowed to stop the call:
                       a call in the default style beats no call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# The languages a reminder call can be spoken in. Same five as
# message_builder.SPOKEN_LANGUAGES; repeated rather than imported so this
# module stays free of the message builder's database models.
OPENING_LANGUAGES = ("english", "tamil", "telugu", "kannada", "malayalam")

TONES = ("warm", "formal", "gentle")
DEFAULT_TONE = "warm"

# Long enough for a real sentence or a short list, short enough that an owner
# cannot paste a second prompt in.
MAX_OPENING_CHARS = 300
MAX_CALLER_CHARS = 150
MAX_FACTS_CHARS = 800

# The blanks an owner may use in an opening sentence.
NAME_BLANK = "{name}"
REMINDER_BLANK = "{reminder}"
_ANY_BLANK = re.compile(r"\{[^{}]*\}")


@dataclass(frozen=True)
class CallStyle:
    tone: str = DEFAULT_TONE
    caller: str = ""
    facts: str = ""
    openings: dict[str, str] = field(default_factory=dict)


def _one_line(value: object) -> str:
    """A single line: newlines and runs of spaces become one space."""
    return " ".join(str(value or "").split())


def _clean_facts(value: object) -> str:
    """Several lines allowed, but no blank ones and no trailing spaces."""
    lines = [" ".join(line.split()) for line in str(value or "").splitlines()]
    return "\n".join(line for line in lines if line)


def validate_call_style(raw: object) -> dict:
    """
    Check what the owner is saving, and return it cleaned.

    Raises ValueError with a sentence an owner can act on. The dashboard
    shows that sentence as it is.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Call style must be a set of choices, not a single value.")

    tone = _one_line(raw.get("tone")) or DEFAULT_TONE
    if tone not in TONES:
        raise ValueError(f"Tone must be one of: {', '.join(TONES)}.")

    caller = _one_line(raw.get("caller"))
    if len(caller) > MAX_CALLER_CHARS:
        raise ValueError(
            f"\"Who is calling\" is {len(caller)} characters. Keep it under {MAX_CALLER_CHARS}."
        )

    facts = _clean_facts(raw.get("facts"))
    if len(facts) > MAX_FACTS_CHARS:
        raise ValueError(
            f"Extra facts are {len(facts)} characters. Keep them under {MAX_FACTS_CHARS}."
        )

    openings_raw = raw.get("openings") or {}
    if not isinstance(openings_raw, dict):
        raise ValueError("Opening sentences must be given per language.")
    openings: dict[str, str] = {}
    for language, text in openings_raw.items():
        if language not in OPENING_LANGUAGES:
            raise ValueError(f"Unknown language for an opening sentence: {language}.")
        text = _one_line(text)
        if not text:
            continue  # empty means "use the built-in sentence"
        if len(text) > MAX_OPENING_CHARS:
            raise ValueError(
                f"The {language} opening is {len(text)} characters. "
                f"Keep it under {MAX_OPENING_CHARS}."
            )
        # The opening is the one sentence that says what the call is about.
        # Without the reminder in it, Amma hears her name and nothing else.
        if REMINDER_BLANK not in text:
            raise ValueError(
                f"The {language} opening must include {REMINDER_BLANK}, so the person "
                "hears what the reminder is."
            )
        unknown = [b for b in _ANY_BLANK.findall(text) if b not in (NAME_BLANK, REMINDER_BLANK)]
        if unknown:
            raise ValueError(
                f"The {language} opening uses {unknown[0]}. Only {NAME_BLANK} and "
                f"{REMINDER_BLANK} can be filled in."
            )
        openings[language] = text

    cleaned: dict = {"tone": tone}
    if caller:
        cleaned["caller"] = caller
    if facts:
        cleaned["facts"] = facts
    if openings:
        cleaned["openings"] = openings
    return cleaned


def read_call_style(voice_config: dict | None) -> CallStyle:
    """
    The call style to use on a call. Never raises.

    Anything that would fail validation is dropped field by field, so one bad
    opening does not also throw away a good tone.
    """
    raw = (voice_config or {}).get("call_style")
    if not isinstance(raw, dict):
        return CallStyle()

    tone = _one_line(raw.get("tone"))
    caller = _one_line(raw.get("caller"))[:MAX_CALLER_CHARS]
    facts = _clean_facts(raw.get("facts"))[:MAX_FACTS_CHARS]

    openings: dict[str, str] = {}
    openings_raw = raw.get("openings")
    if isinstance(openings_raw, dict):
        for language, text in openings_raw.items():
            try:
                checked = validate_call_style({"openings": {language: text}})
            except ValueError:
                continue
            if language in checked.get("openings", {}):
                openings[language] = checked["openings"][language]

    return CallStyle(
        tone=tone if tone in TONES else DEFAULT_TONE,
        caller=caller,
        facts=facts,
        openings=openings,
    )


def render_opening(template: str, *, name: str, reminder: str) -> str:
    """
    Fill the blanks. Plain replacement, not str.format: an owner's stray
    brace must not crash a call at 21:00.
    """
    return template.replace(NAME_BLANK, name).replace(REMINDER_BLANK, reminder)
