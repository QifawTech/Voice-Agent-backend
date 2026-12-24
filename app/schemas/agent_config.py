"""
Voice Agent Platform — Agent Config Schemas

Request and response shapes for an agent's own WhatsApp, email and phone
details. The response never carries a password or token: secrets come back
only as "saved" or "not saved".
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

ChannelName = Literal["email", "whatsapp", "call"]


class ChannelSettingsView(BaseModel):
    channel: ChannelName
    # Whether the agent's own details are switched on.
    is_enabled: bool
    # Plain values only. Secrets are never in here.
    values: dict[str, Any]
    # e.g. {"password": true} — saved or not, never the value.
    secrets_saved: dict[str, bool]
    # What a reminder on this agent uses right now:
    #   own       the agent's own details
    #   platform  the platform's shared details from .env
    #   off       nothing; this channel is skipped
    #   broken    own details saved, but the server cannot read the secret
    status: Literal["own", "platform", "off", "broken"]
    note: str | None = None
    platform_available: bool
    updated_at: str | None = None


class AgentConfigResponse(BaseModel):
    channels: list[ChannelSettingsView]
    # Where an owner with their own Meta app points its webhook.
    whatsapp_webhook_url: str


class ChannelSettingsUpdate(BaseModel):
    is_enabled: bool = True
    # Field name -> value. A blank secret keeps the one already saved.
    values: dict[str, Any] = Field(default_factory=dict)


class ChannelTestRequest(BaseModel):
    # Email only: where to send the test message.
    to: str | None = None


class ChannelTestResult(BaseModel):
    ok: bool
    message: str
    # Which details were tested: "agent" (yours) or "platform".
    source: str | None = None
