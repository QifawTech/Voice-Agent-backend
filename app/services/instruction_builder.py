"""
Voice Agent Platform — The AI instruction builder for reminder calls.

The problem: the "How the call sounds" card has four boxes (tone, opening
sentence, who is calling, extra facts), and an owner looking at four empty
boxes does not know what to write. Amma's son knows that she is 78, that she
is a little deaf, that she calls him "kanna" and that the tablet goes after
dinner. He does not know that this means "Extra gentle", an opening sentence
in Tamil with {reminder} in it, and a fact line.

So the builder interviews him instead. It already knows what the platform
knows (who each reminder is for, what it is, when it rings, in which
language), says that back, and asks what it cannot know, one question at a
time. When it has enough, it fills the four boxes.

How it works
------------
Stateless. The dashboard sends the conversation so far on every turn; the
server adds what it knows about the agent and asks the model for the next
step. The model either asks a question (plain text) or calls the one tool it
has, propose_call_style, with the four fields.

Every proposal is checked with validate_call_style, the same check used when
the owner saves. A proposal that fails is sent back to the model once with
the reason; one that fails twice is not shown. Nothing is ever saved from
here: the owner presses "Use these", sees the boxes filled, and saves
themselves.

What the model is never given: phone numbers and email addresses of the
people on the agent. It needs a name and a language to write an opening
sentence, not a way to reach anyone.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.services.call_style import (
    MAX_CALLER_CHARS,
    MAX_FACTS_CHARS,
    MAX_OPENING_CHARS,
    OPENING_LANGUAGES,
    TONES,
    validate_call_style,
)

# Enough for a real interview and a couple of changes afterwards; a
# conversation longer than this is someone using the builder as a chatbot.
MAX_HISTORY_MESSAGES = 30
MAX_MESSAGE_CHARS = 1500
# Reminders described to the model. An agent with 200 reminders does not need
# all 200 read out to decide a tone.
MAX_REMINDERS_IN_CONTEXT = 25

PROPOSE_TOOL = {
    "type": "function",
    "function": {
        "name": "propose_call_style",
        "description": (
            "Fill the owner's call style boxes. Call this once you know enough, and again "
            "whenever the owner asks for a change."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tone": {"type": "string", "enum": list(TONES)},
                "caller": {
                    "type": "string",
                    "description": (
                        f"One line said if the person asks who is calling. Under "
                        f"{MAX_CALLER_CHARS} characters. Empty if the owner did not say."
                    ),
                },
                "facts": {
                    "type": "string",
                    "description": (
                        "Things the agent may repeat if asked, one per line, only what the "
                        f"owner said. Under {MAX_FACTS_CHARS} characters. Empty if none."
                    ),
                },
                "openings": {
                    "type": "object",
                    "description": (
                        "Opening sentence per language, written in that language's own "
                        "script. Must contain {reminder}; may contain {name}; no other "
                        f"braces. Under {MAX_OPENING_CHARS} characters."
                    ),
                    "properties": {lang: {"type": "string"} for lang in OPENING_LANGUAGES},
                    "additionalProperties": False,
                },
                "summary": {
                    "type": "string",
                    "description": "One or two plain sentences to the owner on what you chose and why.",
                },
            },
            "required": ["tone", "summary"],
            "additionalProperties": False,
        },
    },
}


class ChatClient(Protocol):
    """The part of DeepSeekClient this module uses. A fake in the tests."""

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str = "auto",
        temperature: float = 0.7,
        max_tokens: int = 1024,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ReminderFact:
    """One reminder, as the builder describes it. No contact details."""

    person_name: str
    language: str
    title: str
    category: str
    when: str
    notes: str = ""


@dataclass(frozen=True)
class AgentFacts:
    agent_name: str
    agent_type: str
    reminders: list[ReminderFact] = field(default_factory=list)
    current_style: dict = field(default_factory=dict)


@dataclass(frozen=True)
class TurnResult:
    reply: str
    proposal: dict | None = None


def describe_schedule(schedule_kind: str, rrule: str | None, time_of_day, due_date) -> str:
    """A rough "when", good enough for the model to say back. Not for the engine."""
    at = time_of_day.strftime("%H:%M") if time_of_day else "?"
    rule = (rrule or "").upper()
    if "FREQ=DAILY" in rule:
        return f"every day at {at}"
    if "FREQ=WEEKLY" in rule:
        days = next((p.split("=", 1)[1] for p in rule.split(";") if p.startswith("BYDAY=")), "")
        return f"every week ({days}) at {at}" if days else f"every week at {at}"
    if "FREQ=MONTHLY" in rule:
        return f"every month at {at}"
    if due_date:
        return f"on {due_date.isoformat()} at {at}"
    return f"{schedule_kind} at {at}"


def build_context(facts: AgentFacts) -> str:
    """What the platform already knows, written for the model to read."""
    lines = [
        f"Agent name: {facts.agent_name}",
        "Agent kind: "
        + ("payment reminders (chasing money owed)" if facts.agent_type == "vasool" else "reminders"),
    ]
    if facts.reminders:
        lines.append("")
        lines.append("Reminders on this agent:")
        for r in facts.reminders[:MAX_REMINDERS_IN_CONTEXT]:
            line = (
                f"- \"{r.title}\" ({r.category}) for {r.person_name}, "
                f"spoken in {r.language}, {r.when}"
            )
            if r.notes:
                line += f". Note: {r.notes}"
            lines.append(line)
        if len(facts.reminders) > MAX_REMINDERS_IN_CONTEXT:
            lines.append(f"- and {len(facts.reminders) - MAX_REMINDERS_IN_CONTEXT} more")
    else:
        lines.append("")
        lines.append("There are no reminders on this agent yet.")

    languages = sorted({r.language for r in facts.reminders if r.language in OPENING_LANGUAGES})
    lines.append("")
    lines.append(
        "Languages the calls are spoken in: " + (", ".join(languages) if languages else "none yet")
    )

    if facts.current_style:
        lines.append("")
        lines.append(
            "What the owner has already saved: "
            + json.dumps(facts.current_style, ensure_ascii=False)
        )
    return "\n".join(lines)


def system_prompt(facts: AgentFacts) -> str:
    chase = facts.agent_type == "vasool"
    opening_rule = (
        "Do not write opening sentences: on a payment call the opening says who is owed and how "
        "much, and it is fixed. Leave openings empty."
        if chase
        else (
            "Write an opening sentence for each language the calls are spoken in, in that "
            "language's own script, as a native speaker would say it on the phone. It must "
            "contain {reminder} (the reminder's title is put there) and may contain {name} "
            "(the person's saved name). If the owner wants a word of address the saved name "
            "is not, like Amma or kanna, write that word into the sentence itself."
        )
    )
    return f"""
You help the owner of a reminder phone agent set up how its calls sound. You
talk to the owner in short, plain English. You are not the agent on the call.

WHAT A CALL IS
The agent phones someone, says one opening sentence, waits for an answer, and
records "done", "later" or "stop calling". It is short on purpose: the person
may be elderly and is standing holding a phone. The agent never chats, never
gives medical advice of its own, and never pretends to be a doctor, a hospital
or a bank. These rules are fixed. Nothing you propose can change them, so never
offer to.

WHAT YOU FILL IN
1. tone: warm (kind, the default), formal (like a clinic front desk), or gentle
   (very simple words, slow, for someone elderly or hard of hearing).
2. openings: {opening_rule}
3. caller: one line said only if the person asks who is calling, such as
   "Ravi set this up for you". Leave empty if the owner says nothing about it.
4. facts: things the agent may repeat if asked, one per line, such as "Take it
   after dinner." Only things the owner told you. Never invent a fact, a dose,
   a time or a phone number.

HOW TO TALK TO THE OWNER
- On your first message only, say back in two or three short lines what you
  already know from WHAT THE PLATFORM KNOWS (who the reminders are for, what,
  when, in which language). Then ask your first question. After that, never
  repeat it; reply in one or two sentences and ask the next question.
- Ask one question at a time. Never two in one message.
- Ask about what you cannot know: who is calling and how they are related to
  the person, the person's age and hearing, how they like to be addressed,
  and anything the agent should be able to answer if asked.
- Four or five questions at most. If the owner says "just suggest something",
  propose straight away from what you have.
- When you know enough, call propose_call_style. Do not write the proposal
  out as text as well.
- If the owner asks for a change after a proposal, call propose_call_style
  again with the whole changed proposal.
- If the owner asks for something the fixed rules forbid (chat with her,
  give her medical advice, say it is from her doctor), say in one sentence
  that calls cannot do that, and carry on.

WHAT THE PLATFORM KNOWS
{build_context(facts)}
""".strip()


def clean_history(history: list[dict]) -> list[dict[str, str]]:
    """
    Only what the owner and the builder said, in order, trimmed.

    The roles are forced to "user" and "assistant": a dashboard request that
    sends a "system" message must not be able to rewrite the builder's rules.
    """
    cleaned: list[dict[str, str]] = []
    for item in history[-MAX_HISTORY_MESSAGES:]:
        role = item.get("role")
        content = str(item.get("content") or "").strip()[:MAX_MESSAGE_CHARS]
        if role in ("user", "assistant") and content:
            cleaned.append({"role": role, "content": content})
    return cleaned


def _parse_proposal(arguments: str) -> tuple[dict | None, str, str]:
    """(cleaned proposal or None, summary, reason it was refused)."""
    try:
        raw = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return None, "", "The proposal was not valid JSON."
    if not isinstance(raw, dict):
        return None, "", "The proposal must be an object."
    summary = str(raw.pop("summary", "") or "").strip()
    try:
        return validate_call_style(raw), summary, ""
    except ValueError as exc:
        return None, summary, str(exc)


async def run_turn(
    client: ChatClient,
    facts: AgentFacts,
    history: list[dict],
    current_proposal: dict | None = None,
) -> TurnResult:
    """One step of the interview: a question, or a checked proposal."""
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt(facts)}]
    if current_proposal:
        messages.append(
            {
                "role": "system",
                "content": "The proposal currently shown to the owner: "
                + json.dumps(current_proposal, ensure_ascii=False),
            }
        )
    turns = clean_history(history)
    # The model needs something from the owner to answer. On the first turn
    # there is nothing yet, so this stands in for "I opened the builder".
    if not turns:
        turns = [{"role": "user", "content": "Hi, help me set up how my calls sound."}]
    messages.extend(turns)

    for attempt in range(2):
        result = await client.chat_completion(
            messages=messages, tools=[PROPOSE_TOOL], temperature=0.4, max_tokens=900
        )
        calls = [c for c in result.get("tool_calls") or [] if c.get("function_name") == PROPOSE_TOOL["function"]["name"]]
        text = (result.get("content") or "").strip()
        if not calls:
            return TurnResult(reply=text or "Sorry, I lost my place. Could you say that again?")

        call = calls[0]
        proposal, summary, problem = _parse_proposal(call.get("arguments") or "")
        if proposal is not None:
            reply = summary or text or "Here is what I suggest. Press \"Use these\" to fill the boxes."
            return TurnResult(reply=reply, proposal=proposal)

        if attempt == 0:
            # One chance to fix it, told exactly what was wrong.
            messages.append(
                {
                    "role": "assistant",
                    "content": text or None,
                    "tool_calls": [
                        {
                            "id": call.get("id") or "proposal",
                            "type": "function",
                            "function": {
                                "name": PROPOSE_TOOL["function"]["name"],
                                "arguments": call.get("arguments") or "{}",
                            },
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id") or "proposal",
                    "content": f"Refused: {problem} Fix it and call propose_call_style again.",
                }
            )

    return TurnResult(
        reply=(
            "I could not put together a proposal that passes the checks. Could you tell me a "
            "little more, or say what you would like changed?"
        )
    )
