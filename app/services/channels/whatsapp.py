"""
Voice Agent Platform — WhatsApp Channel (phase 4)

The problem: the call gets attention, but nothing stays behind.

A reminder call is over the moment it ends. Nothing is left in anyone's hand —
no amount to read back, no link to tap, nothing to look at again at midnight.
A son who is told on the phone that his mother's reminder went out has nothing
to check. WhatsApp is the rung that leaves something behind, and the buttons on
it close the reminder with one tap and no typing, which is the same answer loop
as a phone call at a fraction of the cost.

What this adapter does: it posts one pre-approved template to Meta's Cloud API,
with the person's language, the reminder's title, and a payload on each button
carrying the occurrence id. That is all. The wording lives in
`whatsapp_templates.py` because Meta owns it, and what a tapped button means
lives in the webhook because that is where the tap arrives.

What "sent" means here, and why it is the weakest of the three
-------------------------------------------------------------
Email is sent when the mail server takes it. A call is sent only when a human
answers. WhatsApp is sent when Meta accepts the message for delivery — which
is weaker than both: accepted is not delivered, delivered is not read, and read
is not understood. Meta reports delivery and read separately, over the same
webhook, and this adapter does not wait for either; waiting would block the
tick loop on somebody else's push notification.

So a `sent` row here means "Meta took it". The honest consequence is that the
escalation ladder must keep climbing after WhatsApp unless the person actually
answers, which is exactly what the engine already does: a rung that does not
produce an answer within the wait moves to the next one.

Why there is no free-text fallback
----------------------------------
It would be easy to send a plain text message when no template fits. It would
also be silently broken: outside a 24-hour window from the person's own last
message, Meta rejects business-initiated free text, and the rejection counts
against the sending number's quality score. On the shared number, enough of
those take down every account on the platform. So a reminder with no template
it can fill is skipped with a reason, and goes by email instead.
"""

import httpx

from app.logger import get_logger
from app.models.occurrence import Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.services.channels.base import SendResult
from app.services.channel_settings import WhatsAppSettings, agent_of, resolve
from app.services.message_builder import Message
from app.services.whatsapp_approvals import (
    TEMPLATE_UNAVAILABLE_CODES,
    ApprovalBook,
    load_book,
    mark_unavailable,
)
from app.services.whatsapp_preferences import allow_marketing
from app.services.whatsapp_resolver import resolve_template
from app.config import get_settings

logger = get_logger(__name__)


# A Meta error code is not an explanation. These are, and they are what someone
# reads on the dashboard when a reminder did not arrive — so they say what
# happened to the message, not what happened to the API.
#
# The split also decides the log level. A person who is not on WhatsApp is a
# warning and the ladder should carry on; a template that does not exist, or a
# number that is blocked, is an error worth waking somebody for, because it
# will fail identically for every other account on that number.
_META_REASONS = {
    131026: "That number is not on WhatsApp, or cannot receive messages.",
    131047: "WhatsApp needs an approved template to start this conversation.",
    131051: "WhatsApp refused this kind of message.",
    132000: "The template was sent the wrong number of values.",
    132001: "That template does not exist, or is not approved in this language.",
    132005: "The filled-in template was too long for WhatsApp.",
    132007: "The template was rejected by WhatsApp's content rules.",
    132015: "Meta has paused this template, so it cannot be sent right now.",
    132016: "Meta has disabled this template.",
    133010: "This sending number is not registered with WhatsApp.",
    131031: "This WhatsApp account is locked.",
    368: "This sending number is temporarily blocked for policy violations.",
    130429: "WhatsApp is rate limiting this number right now.",
    131056: "Too many messages to this person in a short time.",
}

# Codes that mean "this message, this person, right now" rather than "this
# setup is broken". Everything not in here gets logged as an error.
_PER_MESSAGE_CODES = {131026, 131047, 131051, 130429, 131056}


def normalise_number(raw: str | None) -> str | None:
    """
    A WhatsApp recipient, as Meta wants it: digits only, with country code.

    People are typed in by hand — "+91 98410 00000", "098410 00000",
    "9876543210" — and Meta accepts none of those spellings but the last with a
    country code in front. A bare ten-digit number is treated as Indian,
    because every default in this platform already is: Asia/Kolkata timezone,
    rupees in the cost column, and the languages it speaks. A number that is
    neither ten digits nor already carrying a country code is returned as-is
    and left for Meta to reject, rather than being mangled into a different
    person's number.
    """
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return None
    if len(digits) == 10:
        return "91" + digits
    # "0" + 10 digits is how an Indian number is often written down.
    if len(digits) == 11 and digits.startswith("0"):
        return "91" + digits[1:]
    return digits


class WhatsAppChannel:
    """Sends approved WhatsApp templates through Meta's Cloud API."""

    name = "whatsapp"
    provider = "meta-cloud"

    def __init__(self, client_factory=None, book_loader=None) -> None:
        # Injected so the tests can send a thousand messages with no Meta
        # account and no network, the same way the voice channel takes an API
        # factory and the engine takes its channel map.
        self._client_factory = client_factory
        # Where Meta's approvals come from. Tests pass a fixed book; real use
        # reads the synced rows for the agent's WhatsApp account.
        self._book_loader = book_loader

    async def approvals_for(self, wa: WhatsAppSettings) -> ApprovalBook:
        """
        What Meta has approved for this sender's account.

        If the rows cannot be read, the pre-sync book is used rather than
        refusing to send: it holds only templates known to be approved, so the
        worst case is the behaviour from before syncing existed.
        """
        if self._book_loader is not None:
            return await self._book_loader(wa)
        if not wa.business_account_id:
            return ApprovalBook.assumed()
        try:
            from app.database import async_session_factory

            async with async_session_factory() as db:
                return await load_book(db, wa.business_account_id)
        except Exception as exc:  # noqa: BLE001 — must never reach the tick loop
            logger.error("whatsapp_approvals_unreadable", error=str(exc))
            return ApprovalBook.assumed(wa.business_account_id)

    def is_configured(self) -> bool:
        """Whether the platform number exists. Kept for callers with no reminder."""
        return resolve("whatsapp").ready

    def readiness_for(self, reminder: Reminder | None) -> tuple[bool, str | None]:
        """
        Whether this reminder's agent can send WhatsApp, and if not, why.

        The agent's own number when the owner saved one in Agent config,
        otherwise the platform's shared number.
        """
        resolved = resolve("whatsapp", agent_of(reminder))
        return resolved.ready, resolved.reason

    def _client(self, timeout: int) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(timeout=timeout)

    async def send(
        self,
        *,
        person: Person,
        reminder: Reminder,
        occurrence: Occurrence,
        message: Message,
    ) -> SendResult:
        """
        Post one template. Must not raise — see Channel.send.

        `message` is the composed email wording and is deliberately unused:
        WhatsApp cannot send it. It stays in the signature because the engine
        drives every channel through one interface, and an adapter that needed
        a different call would be the thing that makes Nudge and Vasool two
        products instead of one.
        """
        resolved = resolve("whatsapp", agent_of(reminder))
        if not resolved.ready:
            return SendResult.skipped(
                self.provider, resolved.reason or "WhatsApp is not set up."
            )
        wa: WhatsAppSettings = resolved.settings

        to = normalise_number(person.address_for("whatsapp"))
        if not to:
            return SendResult.skipped(
                self.provider,
                f"{person.name} has no phone or WhatsApp number on file.",
            )

        # The same resolver the preview uses, so what the owner saw on the
        # dashboard is what goes out.
        book = await self.approvals_for(wa)
        resolution = resolve_template(
            person=person,
            reminder=reminder,
            occurrence=occurrence,
            book=book,
            allow_marketing=allow_marketing(agent_of(reminder)),
        )
        if resolution.message is None:
            logger.info(
                "whatsapp_no_template",
                occurrence_id=str(occurrence.id),
                intent=resolution.intent,
                stage=resolution.stage,
                reason=resolution.reason,
            )
            return SendResult.skipped(self.provider, resolution.reason)
        template = resolution.message
        if resolution.warnings:
            logger.info(
                "whatsapp_template_warnings",
                occurrence_id=str(occurrence.id),
                template=template.name,
                warnings=resolution.warnings,
            )

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "template",
            "template": {
                "name": template.name,
                "language": {"code": template.language},
                "components": self._components(template),
            },
        }

        url = (
            f"{get_settings().WHATSAPP_GRAPH_BASE_URL}/{wa.api_version}"
            f"/{wa.phone_number_id}/messages"
        )
        headers = {
            "Authorization": f"Bearer {wa.access_token}",
            "Content-Type": "application/json",
        }

        try:
            async with self._client(wa.timeout) as client:
                response = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException:
            logger.warning(
                "whatsapp_timeout",
                occurrence_id=str(occurrence.id),
                template=template.name,
            )
            return SendResult.failed(
                self.provider,
                "WhatsApp did not answer in time.",
                recipient=to,
            )
        except Exception as exc:  # noqa: BLE001 — must never reach the tick loop
            logger.error(
                "whatsapp_send_error",
                occurrence_id=str(occurrence.id),
                error=str(exc),
            )
            return SendResult.failed(
                self.provider, f"Could not reach WhatsApp: {exc}", recipient=to
            )

        result = self._read_response(
            response,
            to=to,
            occurrence=occurrence,
            template_name=template.name,
            cost=wa.cost_per_message,
        )
        if result.status == "failed":
            await self._forget_if_unavailable(wa, template, response, result.error)
        return result

    async def _forget_if_unavailable(self, wa, template, response, why) -> None:
        """
        Meta said the template itself is unusable (paused, disabled, gone).

        Written into the approvals at once, so the next reminder skips it
        rather than failing the same way until the next sync. Never raises.
        """
        try:
            code = (response.json().get("error") or {}).get("code")
        except Exception:  # noqa: BLE001
            return
        if code not in TEMPLATE_UNAVAILABLE_CODES or not wa.business_account_id:
            return
        try:
            from app.database import async_session_factory

            async with async_session_factory() as db:
                await mark_unavailable(
                    db, wa.business_account_id, template.name, template.language,
                    f"Meta refused it at send time (code {code}): {why}",
                )
        except Exception as exc:  # noqa: BLE001 — must never reach the tick loop
            logger.error("whatsapp_mark_unavailable_failed", error=str(exc))

    def _components(self, template) -> list[dict]:
        """
        The template's blanks and its buttons, in the shape Meta expects.

        The button components are what make a tap come back to us. Without
        them the message still arrives and the buttons still show, but every
        reply carries an empty payload and the webhook cannot tell which
        reminder was answered.
        """
        components: list[dict] = []
        if template.params:
            components.append(
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": value} for value in template.params
                    ],
                }
            )
        for index, payload in enumerate(template.button_payloads):
            components.append(
                {
                    "type": "button",
                    "sub_type": "quick_reply",
                    "index": str(index),
                    "parameters": [{"type": "payload", "payload": payload}],
                }
            )
        return components

    def _read_response(
        self,
        response,
        *,
        to: str,
        occurrence: Occurrence,
        template_name: str,
        cost: float = 0.0,
    ) -> SendResult:
        """Turn Meta's answer into one delivery row."""

        try:
            body = response.json()
        except ValueError:
            body = {}

        if response.status_code < 400:
            messages = body.get("messages") or []
            message_id = messages[0].get("id") if messages else None
            logger.info(
                "whatsapp_sent",
                occurrence_id=str(occurrence.id),
                template=template_name,
                message_id=message_id,
            )
            return SendResult(
                status="sent",
                provider=self.provider,
                recipient=to,
                provider_message_id=message_id,
                cost=cost or None,
            )

        error = body.get("error") or {}
        code = error.get("code")
        reason = _META_REASONS.get(code)
        if reason is None:
            detail = error.get("message") or f"HTTP {response.status_code}"
            reason = f"WhatsApp refused the message: {detail}"

        if code in _PER_MESSAGE_CODES:
            logger.warning(
                "whatsapp_not_delivered",
                occurrence_id=str(occurrence.id),
                code=code,
                reason=reason,
            )
        else:
            logger.error(
                "whatsapp_send_failed",
                occurrence_id=str(occurrence.id),
                code=code,
                template=template_name,
                reason=reason,
            )

        return SendResult.failed(self.provider, reason, recipient=to)
