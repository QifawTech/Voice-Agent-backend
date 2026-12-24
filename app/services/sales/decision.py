"""
Sales Assistant — what to do with one customer message.

The problem: not every message needs the AI
-------------------------------------------
Priya taps a WhatsApp link and sends "Hi". Calling an AI to answer "Hi" costs
money and a few seconds, and the owner would rather she saw his own welcome,
word for word. When she taps "Price list", the owner already decided what
that button sends. When she says STOP, the answer must be certain, not
"probably". So the engine decides as much as it can with plain rules, and only
hands the rest to the AI.

This module is that decision, and nothing else. It reads no database and
sends nothing: it takes what is known about the chat, the message, and (for a
tap) the button that was tapped, and returns a list of actions.

Order:

  1. Reactions are kept, never answered.
  2. The agent is switched off: keep it, do nothing.
  3. STOP: record the opt-out for THIS business, confirm once.
  4. The owner has taken over: keep it, do nothing.        (phase 4 sets this)
  5. A button tap: run that button's action. No AI, unless the action is
     "ask AI". A tap on a button that no longer exists goes to the AI with
     the button's title, so the customer still gets an answer.
  6. A new chat whose first message is only a greeting: the welcome (the
     saved welcome message with its buttons, or the welcome text). No AI.
  7. A new chat whose first message is a real question: the AI answers it
     and greets in the same reply (one message, not two).
  8. Any other text: the AI.
  9. A photo, voice note or other media: the owner is told (the AI cannot
     see it), and the customer gets the fallback message.
  If the AI is switched off, every "AI" above becomes the fallback message,
  and the chat is flagged for the owner.

Nothing here knows what the business sells. Every text comes from the
agent's settings or saved messages.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from app.services.sales.config import SalesConfig, render
from app.services.whatsapp_templates import STOP_WORDS

# STOP for a sales chat. The reminder list minus "cancel", "end" and "quit":
# in a shop's chat "cancel" alone usually means "cancel my order", and
# treating it as an opt-out would silently end a customer's chat.
SALES_STOP_WORDS = frozenset(STOP_WORDS - {"cancel", "end", "quit"}) | {
    "opt out",
    "optout",
    "stop all",
    "unsubscribe me",
}

# The whole message, to undo STOP. Only the customer can do this: it is their
# consent, written by them, so promotions may resume. Nothing else resumes them.
SALES_START_WORDS = frozenset({"start", "unstop", "subscribe", "resume messages"})

# What an opted-out customer's message means. STOP is a marketing opt-out:
# no automatic replies, no welcome, no offers, no AI. But they may still need
# help ("Write to us any time"), so a person sees it and can answer by hand.
OPTED_OUT_SUPPORT = ("Wrote in after opting out (STOP). Only a person should reply, and not with promotions. "
                     "They can send START to receive messages again.")

# Words that are only a greeting in the languages the platform serves. Matched
# against the whole message, after punctuation and emoji are removed.
GREETINGS = frozenset({
    "hi", "hii", "hiii", "hai", "hello", "helo", "hey", "hlo", "hola",
    "good morning", "good afternoon", "good evening", "gm",
    "vanakkam", "vanakam", "வணக்கம்", "namaste", "namaskar", "नमस्ते",
    "namaskaram", "నమస్కారం", "ನಮಸ್ಕಾರ", "നമസ്കാരം",
    "hi there", "hello there", "ok", "okay", "start",
})

_NOISE_RE = re.compile(r"[^\w\s஀-௿ऀ-ॿఀ-౿ಀ-೿ഀ-ൿ]")
_CODE_RE = re.compile(r"\(([A-Za-z0-9_-]{2,20})\)")


def _clean(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(_NOISE_RE.sub(" ", text).casefold().split())


def is_stop(text: str | None, extra: list[str] | tuple[str, ...] = ()) -> bool:
    """Whether the whole message asks this business to stop. Never a substring."""
    cleaned = _clean(text)
    if not cleaned:
        return False
    return cleaned in SALES_STOP_WORDS or cleaned in {_clean(w) for w in extra}


def is_start(text: str | None) -> bool:
    """Whether the whole message asks to receive messages again."""
    return _clean(text) in SALES_START_WORDS


def looks_like_greeting(text: str | None, prefilled: list[str] | tuple[str, ...] = ()) -> bool:
    """
    Whether a first message is only "hello", so the welcome is the answer.

    True for a greeting word, or for a link's pre-filled opening message sent
    unchanged (a campaign code in brackets is ignored, so "Hi, I saw your
    offer (DIW25)" matches its template). False as soon as it asks something:
    "Hi, do you deliver to Madurai?" deserves an answer, not only a welcome.
    """
    if not text:
        return True
    without_code = _CODE_RE.sub(" ", text)
    cleaned = _clean(without_code)
    if not cleaned:
        return True
    if cleaned in GREETINGS:
        return True
    if any(cleaned == _clean(_CODE_RE.sub(" ", p)) for p in prefilled if p):
        return True
    if "?" in text:
        return False
    words = cleaned.split()
    # "hi sir", "hello team": a greeting word and at most one other word.
    return len(words) <= 2 and words[0] in GREETINGS


# ---------------------------------------------------------------- types


@dataclass(frozen=True)
class Incoming:
    id: str
    kind: str
    text: str | None
    received_at: datetime
    button_id: str | None = None


@dataclass(frozen=True)
class ChatState:
    agent_active: bool
    mode: str  # "ai" | "human"
    opted_out: bool
    customer_name: str | None
    # When the worker last finished with a customer message in this chat.
    last_handled_at: datetime | None
    # Customer messages in this chat already handled (0 for a brand new chat).
    handled_before: int
    # Phase 3. This message is a new arrival through a live campaign: it is
    # greeted like a new conversation, with the campaign's welcome (the
    # processor passes a config whose welcome is the campaign's).
    campaign_entry: bool = False
    # The campaign link's pre-filled text: sent unchanged, it is a greeting.
    prefilled: tuple[str, ...] = ()


@dataclass(frozen=True)
class TappedButton:
    """The button a customer tapped, as found in the business's saved messages."""

    id: str
    title: str
    action: dict


@dataclass(frozen=True)
class Action:
    type: Literal["send_text", "send_saved", "send_media", "send_link", "opt_out", "opt_in", "flag", "ask_ai",
                  "marketing_off", "marketing_on"]
    text: str | None = None
    dedupe_key: str | None = None
    reason: str | None = None
    saved_message_id: str | None = None
    media_id: str | None = None
    url: str | None = None
    instructions: str | None = None
    fold_in_welcome: bool = False
    # For a flag: why, as one of models.sales.ESCALATION_REASONS.
    code: str = "other"


def is_new_conversation(cfg: SalesConfig, state: ChatState, msg: Incoming) -> bool:
    if state.campaign_entry:
        return True
    if state.handled_before == 0 or state.last_handled_at is None:
        return True
    return msg.received_at - state.last_handled_at >= timedelta(hours=cfg.new_conversation_gap_hours)


_KIND_WORDS = {
    "image": "a photo", "document": "a document", "audio": "a voice note",
    "video": "a video", "sticker": "a sticker", "location": "a location",
    "contacts": "a contact card", "order": "an order", "unsupported": "a message WhatsApp could not show us",
}


def _fill(cfg: SalesConfig, state: ChatState, text: str) -> str:
    return render(text, business_name=cfg.business.name, customer_name=state.customer_name)


def _ai_or_fallback(cfg: SalesConfig, state: ChatState, msg: Incoming, *, reason: str,
                    instructions: str | None = None, fold_in_welcome: bool = False) -> list[Action]:
    if cfg.ai_enabled:
        return [Action("ask_ai", instructions=instructions, fold_in_welcome=fold_in_welcome,
                       dedupe_key=f"ai:{msg.id}")]
    return [
        Action("send_text", text=_fill(cfg, state, cfg.fallback_message), dedupe_key=f"fallback:{msg.id}"),
        Action("flag", reason=reason, code="ai_unavailable"),
    ]


def _button_actions(cfg: SalesConfig, state: ChatState, msg: Incoming, button: TappedButton) -> list[Action]:
    a = button.action or {}
    key = f"btn:{msg.id}"
    kind = a.get("type")
    if kind == "send_saved_message":
        return [Action("send_saved", saved_message_id=a.get("saved_message_id"), dedupe_key=key)]
    if kind == "send_text":
        return [Action("send_text", text=_fill(cfg, state, a.get("text") or ""), dedupe_key=key)]
    if kind == "send_media":
        return [Action("send_media", media_id=a.get("media_id"), text=a.get("text"), dedupe_key=key)]
    if kind == "send_link":
        return [Action("send_link", url=a.get("url"), text=a.get("text"), dedupe_key=key)]
    if kind == "ask_ai":
        return _ai_or_fallback(cfg, state, msg, reason=f"Tapped “{button.title}” and AI is off.",
                               instructions=a.get("instructions") or
                               f"The customer tapped the “{button.title}” button. Help them with that.")
    if kind == "request_human":
        return [
            Action("send_text", text=_fill(cfg, state, a.get("text") or cfg.escalation_message), dedupe_key=key),
            Action("flag", reason=f"Tapped “{button.title}”: wants to talk to someone.", code="asked_for_person"),
        ]
    if kind == "opt_out":
        if state.opted_out:
            return []
        out = [Action("opt_out", reason=f"Tapped “{button.title}”")]
        if cfg.stop_reply:
            out.append(Action("send_text", text=_fill(cfg, state, cfg.stop_reply), dedupe_key=f"stop:{msg.id}"))
        return out
    if kind == "stop_promotions":
        # Promotions only. The chat itself, and answers to the customer's own
        # questions, carry on (phase 5).
        out = [Action("marketing_off", reason=f"Tapped “{button.title}”")]
        if cfg.automation.marketing_off_reply:
            out.append(Action("send_text", text=_fill(cfg, state, cfg.automation.marketing_off_reply),
                              dedupe_key=f"stop:{msg.id}"))
        return out
    if kind == "opt_in_marketing":
        out = [Action("marketing_on", reason=f"Tapped “{button.title}”")]
        if cfg.automation.marketing_on_reply:
            out.append(Action("send_text", text=_fill(cfg, state, cfg.automation.marketing_on_reply),
                              dedupe_key=f"start:{msg.id}"))
        return out
    return [Action("flag", reason=f"Tapped “{button.title}”, which has no action set.", code="setup_problem")]


# Buttons that change what the customer agreed to.
_CONSENT_BUTTONS = ("opt_out", "stop_promotions", "opt_in_marketing")


def decide(cfg: SalesConfig, state: ChatState, msg: Incoming, button: TappedButton | None = None) -> list[Action]:
    """The actions for one customer message, in order."""
    if msg.kind == "reaction":
        return []

    # Consent first, before anything can return early. A STOP must count while
    # the assistant is switched off and while a person has the chat: it is the
    # customer's decision, not part of the conversation.
    if msg.kind == "text" and is_stop(msg.text, cfg.extra_stop_words):
        if state.opted_out:
            return []  # already stopped: confirming twice is a second unwanted message
        actions = [Action("opt_out", reason="Said STOP on WhatsApp")]
        if cfg.stop_reply and state.agent_active:
            actions.append(Action("send_text", text=_fill(cfg, state, cfg.stop_reply),
                                  dedupe_key=f"stop:{msg.id}"))
        return actions
    if button is not None and (button.action or {}).get("type") in _CONSENT_BUTTONS and not state.opted_out:
        actions = _button_actions(cfg, state, msg, button)
        return actions if state.agent_active else [a for a in actions if a.type != "send_text"]
    if not state.agent_active:
        return []

    if state.opted_out:
        if msg.kind == "text" and is_start(msg.text):
            out = [Action("opt_in", reason="Sent START on WhatsApp")]
            if cfg.start_reply:
                out.append(Action("send_text", text=_fill(cfg, state, cfg.start_reply), dedupe_key=f"start:{msg.id}"))
            return out
        # Support, not marketing: nothing automatic goes out, and the AI is
        # not run (its answer could never be sent). A person is told.
        return [] if state.mode == "human" else [Action("flag", reason=OPTED_OUT_SUPPORT, code="opted_out_support")]

    if state.mode == "human":
        return []

    if msg.kind in ("button", "interactive"):
        if button is not None:
            return _button_actions(cfg, state, msg, button)
        title = msg.text or msg.button_id or "a button"
        return _ai_or_fallback(cfg, state, msg, reason=f"Tapped “{title}”.",
                               instructions=f"The customer tapped a button titled “{title}”. "
                                            "Help them with that.")

    new = is_new_conversation(cfg, state, msg)
    if msg.kind != "text":
        actions: list[Action] = []
        if new:
            actions.append(_welcome(cfg, state, msg))
        actions.append(Action("flag", reason=f"Sent {_KIND_WORDS.get(msg.kind, 'a message')}.", code="no_answer"))
        if not new:
            actions.append(Action("send_text", text=_fill(cfg, state, cfg.fallback_message),
                                  dedupe_key=f"fallback:{msg.id}"))
        return actions

    if new and looks_like_greeting(msg.text, state.prefilled):
        return [_welcome(cfg, state, msg)]
    if new and not cfg.ai_enabled:
        return [_welcome(cfg, state, msg), Action("flag", reason="Asked something and is waiting for an answer.", code="ai_unavailable")]
    return _ai_or_fallback(cfg, state, msg, reason="Asked something and is waiting for an answer.",
                           fold_in_welcome=new)


def _welcome(cfg: SalesConfig, state: ChatState, msg: Incoming) -> Action:
    if cfg.welcome_saved_message_id:
        return Action("send_saved", saved_message_id=cfg.welcome_saved_message_id,
                      dedupe_key=f"welcome:{msg.id}",
                      text=_fill(cfg, state, cfg.welcome_message))  # text: used if the saved one is gone
    return Action("send_text", text=_fill(cfg, state, cfg.welcome_message), dedupe_key=f"welcome:{msg.id}")
