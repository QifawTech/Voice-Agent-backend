"""
Voice Agent Platform — What WhatsApp says back after a tap.

The problem: Amma taps "Done" on her 9pm tablet and nothing happens. The tick
appears on her son's dashboard, but on her phone the button just sits there.
She cannot tell whether the tap worked, so she taps again, or rings her son to
ask. A reply — "Thank you, Amma. Marked as done ✅" — closes that loop.

Why this is allowed when the reminder itself must be a template: WhatsApp lets
a business send any text it likes for 24 hours after the person last wrote to
it, and a button tap counts as writing. So the reply needs no Meta approval,
and the owner can word it however he likes.

The owner writes four replies on the Agent config page:

  done     after "Done" / "Taken"            blanks: {name} {reminder}
  snooze   after "Remind me later"           blanks: {name} {reminder} {time}
  stop     after STOP, typed or tapped        blanks: {name}
  other    after any other typed message      blanks: {name}

An empty reply means "send nothing" for that action. A reply never saved means
the built-in wording below, so this works before anyone opens the page.

Stored on the agent in voice_config["tap_replies"], beside the call style.

These are fixed texts, not an LLM answering. A business number that chats back
on its own is how WhatsApp starts treating it as a bot, and the number may be
shared with every other business on the platform.

Two readers, as in call_style.py:

  validate_tap_replies  strict. Used when the owner saves. A bad value is
                        refused with a sentence the dashboard shows as is.
  read_tap_replies      forgiving. Used when a tap arrives. A bad value saved
                        some other way falls back to the built-in wording.
"""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from app.logger import get_logger
from app.services.channel_settings import WhatsAppSettings, resolve
from app.config import get_settings

logger = get_logger(__name__)

ACTIONS = ("done", "snooze", "stop", "other")

DEFAULT_REPLIES: dict[str, str] = {
    "done": "Thank you, {name}. {reminder} is marked as done ✅",
    "snooze": "Okay, {name}. I will remind you about {reminder} again at {time}.",
    "stop": "You will not get any more reminders from this number.",
    "other": "Thank you, {name}. Please tap one of the buttons on the reminder to answer it.",
}

# Which blanks make sense where. "{time}" after Done would have nothing to
# say, and after a typed message there is no reminder to name.
ALLOWED_BLANKS: dict[str, tuple[str, ...]] = {
    "done": ("name", "reminder"),
    "snooze": ("name", "reminder", "time"),
    "stop": ("name",),
    "other": ("name",),
}

# Long enough for a warm sentence or two, short enough that a reply stays a
# reply and not a newsletter.
MAX_REPLY_CHARS = 500

_ACTION_NAMES = {
    "done": "the Done reply",
    "snooze": "the Remind me later reply",
    "stop": "the STOP reply",
    "other": "the reply to other messages",
}

_BLANK = re.compile(r"\{([^{}]*)\}")


def _clean(value: object) -> str:
    """Keep the owner's line breaks, drop blank lines and stray spaces."""
    lines = [" ".join(line.split()) for line in str(value or "").splitlines()]
    return "\n".join(line for line in lines if line)


def _blank_problem(action: str, text: str) -> str | None:
    """A sentence saying which blank does not belong here, or None."""
    allowed = ALLOWED_BLANKS[action]
    for found in _BLANK.findall(text):
        if found not in allowed:
            usable = ", ".join("{" + b + "}" for b in allowed)
            return (
                f"{{{found}}} cannot be used in {_ACTION_NAMES[action]}. "
                f"You can use: {usable}."
            )
    return None


def validate_tap_replies(raw: object) -> dict[str, str]:
    """
    Check what the owner is saving, and return all four replies, cleaned.

    Raises ValueError with a sentence an owner can act on.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Replies must be given per action.")

    unknown = [key for key in raw if key not in ACTIONS]
    if unknown:
        raise ValueError(f"Unknown reply: {unknown[0]}.")

    cleaned: dict[str, str] = {}
    for action in ACTIONS:
        # Not sent at all means "keep the built-in wording". Sent empty means
        # "send nothing", and is kept as an empty string so the two stay apart.
        if action not in raw:
            cleaned[action] = DEFAULT_REPLIES[action]
            continue
        text = _clean(raw[action])
        if len(text) > MAX_REPLY_CHARS:
            raise ValueError(
                f"{_ACTION_NAMES[action].capitalize()} is {len(text)} characters. "
                f"Keep it under {MAX_REPLY_CHARS}."
            )
        problem = _blank_problem(action, text)
        if problem:
            raise ValueError(problem)
        cleaned[action] = text
    return cleaned


def read_tap_replies(voice_config: dict | None) -> dict[str, str]:
    """The four replies to use now. Never raises."""
    saved = (voice_config or {}).get("tap_replies")
    if not isinstance(saved, dict):
        return dict(DEFAULT_REPLIES)

    replies: dict[str, str] = {}
    for action in ACTIONS:
        text = saved.get(action)
        if not isinstance(text, str) or len(text) > MAX_REPLY_CHARS or _blank_problem(action, text):
            replies[action] = DEFAULT_REPLIES[action]
        else:
            replies[action] = text
    return replies


def render(text: str, *, name: str = "", reminder: str = "", time: str = "") -> str | None:
    """Fill the blanks. None when there is nothing to send."""
    if not text or not text.strip():
        return None
    values = {"name": name or "", "reminder": reminder or "", "time": time or ""}
    filled = _BLANK.sub(lambda m: values.get(m.group(1), m.group(0)), text)
    # A blank with nothing to put in it leaves a double space or a space
    # before a full stop. Tidy both rather than send "Thank you, ."
    filled = re.sub(r"[ \t]+([,.!?])", r"\1", filled)
    filled = re.sub(r",([.!?])", r"\1", filled)
    filled = re.sub(r"[ \t]{2,}", " ", filled).strip()
    return filled or None


def friendly_time(when: datetime | None, timezone_name: str | None) -> str:
    """'7:45 pm' in the person's own timezone. Empty when unknown."""
    if when is None:
        return ""
    try:
        local = when.astimezone(ZoneInfo(timezone_name or "Asia/Kolkata"))
    except Exception:  # noqa: BLE001 — a bad timezone must not stop the reply
        local = when
    hour = local.hour % 12 or 12
    return f"{hour}:{local.minute:02d} {'am' if local.hour < 12 else 'pm'}"


async def send_text(
    wa: WhatsAppSettings,
    to: str,
    body: str,
    *,
    client_factory=None,
) -> bool:
    """Post one plain text message. Returns whether Meta accepted it. Never raises."""
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"preview_url": False, "body": body},
    }
    url = f"{get_settings().WHATSAPP_GRAPH_BASE_URL}/{wa.api_version}/{wa.phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {wa.access_token}",
        "Content-Type": "application/json",
    }
    try:
        client = client_factory() if client_factory else httpx.AsyncClient(timeout=wa.timeout)
        async with client:
            response = await client.post(url, json=payload, headers=headers)
    except Exception as exc:  # noqa: BLE001 — a failed reply must not fail the tap
        logger.warning("whatsapp_reply_unreachable", error=str(exc))
        return False

    if 200 <= response.status_code < 300:
        return True
    try:
        error = (response.json() or {}).get("error") or {}
    except ValueError:
        error = {}
    logger.warning(
        "whatsapp_reply_refused",
        status=response.status_code,
        code=error.get("code"),
        message=error.get("message"),
    )
    return False


async def send_reply(
    agent,
    to: str | None,
    action: str,
    *,
    name: str = "",
    reminder: str = "",
    time: str = "",
    client_factory=None,
) -> bool:
    """
    Send the owner's reply for one action, from this agent's WhatsApp number.

    Returns whether a reply was sent. Never raises: the tap itself has already
    been handled, and a reply that fails must not undo or repeat it.
    """
    try:
        if not to or agent is None or action not in ACTIONS:
            return False
        text = read_tap_replies(agent.voice_config)[action]
        body = render(text, name=name, reminder=reminder, time=time)
        if body is None:
            return False  # the owner chose to send nothing for this action
        resolved = resolve("whatsapp", agent)
        if not resolved.ready:
            logger.info("whatsapp_reply_skipped", reason=resolved.reason)
            return False
        sent = await send_text(resolved.settings, to, body, client_factory=client_factory)
        logger.info("whatsapp_reply", action=action, sent=sent, agent_id=str(agent.id))
        return sent
    except Exception as exc:  # noqa: BLE001
        logger.error("whatsapp_reply_error", action=action, error=str(exc))
        return False
