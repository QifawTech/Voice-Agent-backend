"""
Voice Agent Platform — What an agent owner allows on WhatsApp

The problem: Meta can quietly refile one of our reminder templates as
MARKETING. A marketing message costs more, Meta limits how often it is
delivered, and the person can mute it as an advert. If the resolver kept
using such a template, Amma's reminder would change kind without anyone
deciding it.

So a template Meta has filed as MARKETING is skipped, and the next truthful
template is tried instead, unless the agent's owner has turned this on.

Stored on the agent, in voice_config["whatsapp_templates"], beside the call
style. Off unless set.
"""

from typing import Any

KEY = "whatsapp_templates"


def allow_marketing(agent: Any) -> bool:
    """Whether this agent's owner allows MARKETING-filed templates. Never raises."""
    config = getattr(agent, "voice_config", None) if agent is not None else None
    raw = (config or {}).get(KEY) if isinstance(config, dict) else None
    return bool(isinstance(raw, dict) and raw.get("allow_marketing") is True)


def with_allow_marketing(voice_config: dict | None, allowed: bool) -> dict:
    """A copy of voice_config with the switch set. Everything else is kept."""
    updated = dict(voice_config or {})
    section = dict(updated.get(KEY) or {})
    section["allow_marketing"] = bool(allowed)
    updated[KEY] = section
    return updated
