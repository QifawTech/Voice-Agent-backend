"""
Sales Assistant — the only code that talks to Meta's send API.

The problem: "did it send?" has three answers, not two
------------------------------------------------------
We ask Meta to send "Vanakkam, welcome to Kanchi Silks". Then one of three
things happens:

  1. Meta answers with a message id.          It was sent.
  2. Meta answers with a clear refusal.       It was not sent.
  3. No answer: a timeout, a dropped
     connection, a 5xx.                       We do not know.

The third case is the dangerous one. If we treat it as "not sent" and try
again, Priya may get the welcome twice. So this module never guesses: it
reports `uncertain`, and outbound.py never retries an uncertain message
blindly. Meta's status webhook usually settles it a moment later, because
every send carries our own message id in `biz_opaque_callback_data` and Meta
echoes it back.

The one case that IS safe to retry without a reply from Meta is a connection
that never opened: if we could not even reach graph.facebook.com, nothing was
sent. That, and Meta's explicit "slow down" codes, are the only retries.

`RecordingSender` stands in for Meta in the simulator and in tests. It never
touches the network.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal, Protocol

import httpx

from app.logger import get_logger
from app.services.channel_settings import WhatsAppSettings
from app.config import get_settings

logger = get_logger(__name__)

# Meta codes that mean "not sent, try again later". Anything else that Meta
# refuses is a final answer.
RETRYABLE_CODES = {
    4,        # application request limit reached
    80007,    # rate limit
    130429,   # cloud API throughput reached
    131056,   # too many messages to this person in a short time
    133004,   # server temporarily unavailable
}

# The sentence an owner reads when a reply did not go out. Short on purpose.
REASONS = {
    131026: "That number is not on WhatsApp, or cannot receive messages.",
    131047: "More than 24 hours since the customer's last message, so WhatsApp needs an approved template.",
    131051: "WhatsApp does not support this kind of message.",
    131056: "Too many messages to this customer in a short time.",
    130429: "WhatsApp is rate limiting this number right now.",
    133010: "This business number is not registered with WhatsApp.",
    131031: "This WhatsApp account is locked.",
    190: "The WhatsApp access token has expired or is wrong.",
    368: "This number is temporarily blocked by WhatsApp for policy reasons.",
    # Templates and promotions (phase 5). None of these is retried: sending
    # again straight away would fail the same way.
    131049: "WhatsApp held back this promotion: this customer has had many marketing messages lately.",
    132000: "The template's blanks did not match what Meta approved. Check its mapping under Messages.",
    132001: "Meta has no template with this name and language. Read templates from Meta again.",
    132015: "Meta has paused this template (low quality). Choose another one.",
    132016: "Meta has disabled this template. Choose another one.",
}


@dataclass(frozen=True)
class SendOutcome:
    result: Literal["sent", "failed", "uncertain"]
    wa_message_id: str | None = None
    error_code: str | None = None
    error: str | None = None
    retryable: bool = False


@dataclass(frozen=True)
class UploadOutcome:
    """Uploading a file to Meta, so a message can carry it by id."""

    ok: bool
    media_id: str | None = None
    error: str | None = None
    # A failed upload never reaches the customer, so it is always safe to
    # try again later (unlike a send).
    retryable: bool = True


class Sender(Protocol):
    async def send(
        self, *, wa: WhatsAppSettings, to: str, message: dict, callback_data: str
    ) -> SendOutcome: ...

    async def upload_media(
        self, *, wa: WhatsAppSettings, data: bytes, mime_type: str, filename: str
    ) -> UploadOutcome: ...


def wire_payload(*, to: str, message: dict, callback_data: str) -> dict:
    """The full body Meta expects, around the type-specific part."""
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        **message,
        # Echoed back on every status webhook for this message, so a send whose
        # answer we lost can still be matched to its row.
        "biz_opaque_callback_data": callback_data,
    }


def text_message(body: str) -> dict:
    return {"type": "text", "text": {"preview_url": False, "body": body}}


class MetaCloudSender:
    """Posts to the WhatsApp Cloud API. Never raises."""

    def __init__(self, client_factory=None) -> None:
        self._client_factory = client_factory

    def _client(self, timeout: int):
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(timeout=timeout)

    async def send(
        self, *, wa: WhatsAppSettings, to: str, message: dict, callback_data: str
    ) -> SendOutcome:
        url = f"{get_settings().WHATSAPP_GRAPH_BASE_URL}/{wa.api_version}/{wa.phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {wa.access_token}",
            "Content-Type": "application/json",
        }
        body = wire_payload(to=to, message=message, callback_data=callback_data)
        try:
            async with self._client(wa.timeout) as client:
                response = await client.post(url, json=body, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # The connection never opened, so nothing reached Meta.
            return SendOutcome("failed", error_code="connect", retryable=True,
                               error=f"Could not reach WhatsApp: {type(exc).__name__}")
        except Exception as exc:  # noqa: BLE001 — timeouts after sending, dropped connections
            return SendOutcome("uncertain", error_code="no_answer",
                               error=f"WhatsApp did not answer ({type(exc).__name__}).")
        return read_response(response)

    async def upload_media(
        self, *, wa: WhatsAppSettings, data: bytes, mime_type: str, filename: str
    ) -> UploadOutcome:
        url = f"{get_settings().WHATSAPP_GRAPH_BASE_URL}/{wa.api_version}/{wa.phone_number_id}/media"
        try:
            async with self._client(max(wa.timeout, 30)) as client:
                response = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {wa.access_token}"},
                    data={"messaging_product": "whatsapp", "type": mime_type},
                    files={"file": (filename, data, mime_type)},
                )
        except Exception as exc:  # noqa: BLE001
            return UploadOutcome(False, error=f"Could not upload the file to WhatsApp ({type(exc).__name__}).")
        try:
            body = response.json()
        except ValueError:
            body = {}
        if 200 <= response.status_code < 300 and body.get("id"):
            return UploadOutcome(True, media_id=str(body["id"]))
        code = (body.get("error") or {}).get("code")
        detail = REASONS.get(code) or (body.get("error") or {}).get("message") or f"HTTP {response.status_code}"
        # Auth and "this file is not allowed" will not fix themselves.
        return UploadOutcome(False, error=f"WhatsApp refused the file: {detail}",
                             retryable=code not in (190, 131053) and response.status_code != 400)


def read_response(response) -> SendOutcome:
    """Turn Meta's HTTP answer into one of the three outcomes."""
    try:
        data = response.json()
    except ValueError:
        data = {}
    status = response.status_code

    if 200 <= status < 300:
        messages = (data or {}).get("messages") or []
        message_id = messages[0].get("id") if messages else None
        if message_id:
            return SendOutcome("sent", wa_message_id=message_id)
        # Accepted, but no id to track it by. Treat as unknown, never resend.
        return SendOutcome("uncertain", error_code="no_id",
                           error="WhatsApp accepted the message but gave no id.")

    error = (data or {}).get("error") or {}
    code = error.get("code")
    if code in RETRYABLE_CODES:
        return SendOutcome("failed", error_code=str(code), retryable=True,
                           error=REASONS.get(code) or "WhatsApp asked us to slow down.")
    if status >= 500 and code is None:
        # A server error without Meta's own error body: it may or may not have
        # been sent.
        return SendOutcome("uncertain", error_code=f"http_{status}",
                           error=f"WhatsApp returned HTTP {status}.")
    detail = REASONS.get(code) or error.get("message") or f"HTTP {status}"
    return SendOutcome("failed", error_code=str(code) if code is not None else f"http_{status}",
                       error=f"WhatsApp refused the message: {detail}"
                       if code not in REASONS else detail)


@dataclass
class RecordingSender:
    """
    Pretends to be Meta. Used by the simulator and every test.

    `script` lets a test say what the next sends should return; when it runs
    out, every send succeeds.
    """

    sent: list[dict] = field(default_factory=list)
    script: list[SendOutcome] = field(default_factory=list)
    uploads: list[dict] = field(default_factory=list)

    async def send(
        self, *, wa: WhatsAppSettings, to: str, message: dict, callback_data: str
    ) -> SendOutcome:
        self.sent.append(
            {"to": to, "phone_number_id": wa.phone_number_id,
             "payload": wire_payload(to=to, message=message, callback_data=callback_data)}
        )
        if self.script:
            return self.script.pop(0)
        return SendOutcome("sent", wa_message_id=f"wamid.SIM.{uuid.uuid4().hex}")

    async def upload_media(
        self, *, wa: WhatsAppSettings, data: bytes, mime_type: str, filename: str
    ) -> UploadOutcome:
        self.uploads.append({"phone_number_id": wa.phone_number_id, "filename": filename,
                             "mime_type": mime_type, "size": len(data)})
        return UploadOutcome(True, media_id=f"SIM-MEDIA-{uuid.uuid4().hex[:12]}")


# The simulator's stand-in for a business's WhatsApp details. Nothing in it can
# reach Meta: there is no token, and RecordingSender never opens a connection.
SIMULATOR_WHATSAPP = WhatsAppSettings(
    phone_number_id="simulator",
    access_token="",
    api_version="v0",
    timeout=1,
    cost_per_message=0.0,
    source="simulator",
)
