"""
Voice Agent Platform — Voice Channel (phase 3)

The problem: a reminder that arrives by email does not reach the person it was
written for. Amma in Chennai has a basic phone, no email and no English. Every
competitor requires the person being reminded to own and operate a smartphone.
This adapter is the single reason this product does not.

What it does: at 21:00 the engine hands this adapter a person, a reminder and a
composed script. It creates a room, asks LiveKit to put the reminder agent in
it, and dials the phone. When the phone is answered the two are talking. The
conversation itself — "have you taken it?", mark done, snooze — belongs to
`app/reminder_agent.py`; this module's whole job is to get a human on the line
and report honestly whether that happened.

The order of the two calls below is load-bearing. The agent is dispatched
BEFORE the phone rings, so that whoever picks up hears a voice immediately.
Dialling first and dispatching after gives the person two seconds of silence,
and two seconds of silence from an unknown number is a hang-up.

What "sent" means here, and why it is stricter than email
--------------------------------------------------------
An email is "sent" when the mail server takes it. A call is only sent when a
human answers: `wait_until_answered` makes LiveKit hold the request open until
the callee picks up, so a ringing-out phone comes back as a failure in this
adapter rather than as a success the dashboard has to walk back later. The
engine's five-minute wait on the call rung then does what it was written for —
it waits for silence, and this adapter has already proved the silence.
"""

import asyncio
import json
from typing import Any, Callable

from livekit import api
from livekit.api.twirp_client import SipCallError, TwirpError

from app.config import get_settings
from app.services.channel_settings import CallSettings, agent_of, resolve
from app.logger import get_logger
from app.models.occurrence import Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.services.channels.base import SendResult
from app.services.message_builder import (
    Message,
    build_spoken,
    business_name,
    call_style_of,
)

logger = get_logger(__name__)


# A SIP code is not an explanation. These are, and they are what a caregiver
# reads on the dashboard when a call did not get through — so they say what
# happened to the phone, not what happened to the protocol.
_SIP_REASONS = {
    404: "That number does not exist on the carrier's network.",
    408: "The phone rang and nobody answered.",
    480: "The phone was unreachable — switched off or out of coverage.",
    486: "The line was busy.",
    487: "The call was cancelled before it was answered.",
    503: "The carrier could not route the call. This is usually the trunk, not the number.",
    603: "The call was declined.",
}

# SIP codes that mean "this phone will not answer right now" as opposed to
# "this setup is broken". The difference matters: the first is worth climbing
# the ladder for, the second is worth waking somebody up about.
_NO_ANSWER_CODES = {408, 480, 486, 487, 603}


def _http_url(url: str) -> str:
    """
    LiveKit's REST client wants http, the rest of the app is configured with ws.

    One line, but it is the difference between a working dial and a connection
    error nobody can place, because LIVEKIT_URL is set once for the whole
    platform and the websocket form is the one the worker and the browser need.
    """
    if url.startswith("wss://"):
        return "https://" + url[len("wss://"):]
    if url.startswith("ws://"):
        return "http://" + url[len("ws://"):]
    return url


class VoiceChannel:
    """Places outbound reminder calls over LiveKit SIP."""

    name = "call"
    provider = "livekit-sip"

    def __init__(self, api_factory: Callable[[], Any] | None = None) -> None:
        # Injected so the tests can place a thousand calls without a carrier,
        # a phone or a LiveKit server — the same reason the engine takes its
        # channel map as an argument.
        self._api_factory = api_factory

    def _build_api(self):
        settings = get_settings()
        if self._api_factory is not None:
            return self._api_factory()
        return api.LiveKitAPI(
            url=_http_url(settings.LIVEKIT_URL),
            api_key=settings.LIVEKIT_API_KEY,
            api_secret=settings.LIVEKIT_API_SECRET,
        )

    def is_configured(self) -> bool:
        """Whether the platform phone line exists. Kept for callers with no reminder."""
        return resolve("call").ready

    def readiness_for(self, reminder: Reminder | None) -> tuple[bool, str | None]:
        """
        Whether this reminder's agent can place a call, and if not, why.

        The caller number is the agent's own when the owner saved one in
        Agent config; the phone line (trunk) is usually the platform's.
        """
        resolved = resolve("call", agent_of(reminder))
        return resolved.ready, resolved.reason

    async def send(
        self,
        *,
        person: Person,
        reminder: Reminder,
        occurrence: Occurrence,
        message: Message,
    ) -> SendResult:
        settings = get_settings()

        resolved = resolve("call", agent_of(reminder))
        if not resolved.ready:
            return SendResult.skipped(
                self.provider, resolved.reason or "Calling is not set up."
            )
        line: CallSettings = resolved.settings

        number = person.phone
        if not number:
            return SendResult.skipped(
                self.provider, f"{person.name} has no phone number on file."
            )

        # The room name carries the attempt, not just the occurrence. A second
        # attempt on the same reminder is a second call, and reusing one room
        # would drop it into a room the previous agent may still be leaving.
        room_name = f"nudge-{occurrence.id}-{occurrence.attempt_no}"

        # The owner's own opening sentence, if they wrote one, goes into the
        # script here; tone and facts are read by the worker from voice_config.
        script = build_spoken(
            reminder=reminder,
            person=person,
            occurrence=occurrence,
            call_style=call_style_of(reminder),
        )
        metadata = json.dumps(
            {
                "kind": "reminder_call",
                "occurrence_id": str(occurrence.id),
                "reminder_id": str(reminder.id),
                "person_id": str(person.id),
                "person_name": person.name,
                # Heard back on payment calls ("OK, arshu?"), and not ordinary
                # Tamil, so the STT is told to expect it. Only payment calls
                # say a business name; the same check build_spoken uses.
                "business_name": (
                    business_name(reminder) if reminder.invoice is not None else None
                ),
                "language": script.language,
                "opening": script.opening,
                "facts": script.facts,
                "confirm_done": script.confirm_done,
                "confirm_snooze": script.confirm_snooze,
                # The voice itself is the agent's decision, not the engine's.
                # Passed through so one account can sound different from
                # another without this adapter knowing anything about voices.
                "voice_config": _voice_config_for(reminder),
            },
            ensure_ascii=False,
        )

        lkapi = self._build_api()
        try:
            # ---- 1. Put the agent in the room, before the phone rings ----
            try:
                await lkapi.agent_dispatch.create_dispatch(
                    api.CreateAgentDispatchRequest(
                        agent_name=settings.CALL_AGENT_NAME,
                        room=room_name,
                        metadata=metadata,
                    )
                )
            except Exception as exc:
                # No agent means a phone that rings and then says nothing. Far
                # better to never dial: an unexplained silent call from an
                # unknown number is how a number gets reported and blocked.
                reason = (
                    f"Could not dispatch the reminder agent "
                    f"({type(exc).__name__}: {exc}). No call was placed."
                )
                logger.error(
                    "call_dispatch_failed",
                    occurrence_id=str(occurrence.id),
                    room=room_name,
                    error=str(exc),
                )
                return SendResult.failed(self.provider, reason, recipient=number)

            # ---- 2. Dial, and wait for a human ----
            request = api.CreateSIPParticipantRequest(
                sip_trunk_id=line.trunk_id,
                sip_call_to=number,
                sip_number=line.from_number,
                room_name=room_name,
                participant_identity=f"phone-{person.id}",
                participant_name=person.name,
                participant_metadata=metadata,
                # A reminder call has nothing to key in, and a reminder that
                # answers its own DTMF prompts is a robocall.
                play_dialtone=False,
                ringing_timeout=_duration(settings.CALL_RINGING_TIMEOUT_SECONDS),
                max_call_duration=_duration(settings.CALL_MAX_DURATION_SECONDS),
                wait_until_answered=True,
            )

            try:
                participant = await asyncio.wait_for(
                    lkapi.sip.create_sip_participant(request),
                    timeout=settings.CALL_PLACE_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                # Belt and braces over ringing_timeout: if LiveKit itself stops
                # answering, the tick must not hang. One stuck call must never
                # hold up the other reminders due in the same minute.
                reason = (
                    f"Gave up waiting for the call to be answered after "
                    f"{settings.CALL_PLACE_TIMEOUT_SECONDS} seconds."
                )
                logger.warning(
                    "call_wait_timeout",
                    occurrence_id=str(occurrence.id),
                    recipient=number,
                )
                return SendResult.failed(self.provider, reason, recipient=number)
            except SipCallError as exc:
                return self._from_sip_error(exc, occurrence, number)
            except TwirpError as exc:
                reason = f"LiveKit refused the call: {exc.code} {exc.message}"
                logger.error(
                    "call_rejected",
                    occurrence_id=str(occurrence.id),
                    recipient=number,
                    error=reason,
                )
                return SendResult.failed(self.provider, reason, recipient=number)
            except Exception as exc:
                # The adapter contract: never raise. A channel that raises
                # takes the tick down and stops every other reminder.
                reason = f"{type(exc).__name__}: {exc}"
                logger.error(
                    "call_failed",
                    occurrence_id=str(occurrence.id),
                    recipient=number,
                    error=reason,
                )
                return SendResult.failed(self.provider, reason, recipient=number)

            sip_call_id = getattr(participant, "sip_call_id", None) or None
            logger.info(
                "call_answered",
                occurrence_id=str(occurrence.id),
                reminder=reminder.title,
                recipient=number,
                room=room_name,
                sip_call_id=sip_call_id,
                language=script.language,
            )
            return SendResult(
                status="sent",
                provider=self.provider,
                recipient=number,
                # The carrier's own call id. It is what a line on the monthly
                # bill is matched against when somebody disputes a charge, and
                # what phase 8 prices a call from.
                provider_message_id=sip_call_id,
                # Not known yet: the call is still in progress. The agent
                # writes the real figure when it hangs up — see
                # app/services/call_accounting.py.
                cost=None,
            )
        finally:
            try:
                await lkapi.aclose()
            except Exception:  # pragma: no cover - closing must never fail a send
                pass

    def _from_sip_error(
        self, exc: SipCallError, occurrence: Occurrence, number: str
    ) -> SendResult:
        """Turn a SIP status into a sentence a caregiver can act on."""
        code = exc.sip_status_code
        reason = _SIP_REASONS.get(code)
        if reason is None:
            phrase = exc.sip_status or "no reason given"
            reason = f"The call did not connect (SIP {code}: {phrase})."

        # Logged at warning for a phone that would not answer, error for a
        # setup that is broken. The difference is whether anyone needs to look.
        level = logger.warning if code in _NO_ANSWER_CODES else logger.error
        level(
            "call_not_connected",
            occurrence_id=str(occurrence.id),
            recipient=number,
            sip_status_code=code,
            reason=reason,
        )
        return SendResult.failed(self.provider, reason, recipient=number)


def _voice_config_for(reminder: Reminder) -> dict:
    """
    The voice settings for this call, from the agent that owns the reminder.

    Falls back to an empty dict, which the worker reads as "use the platform
    defaults". Guarded with getattr because the engine loads the agent
    relationship eagerly and a test fixture may not.
    """
    agent = getattr(reminder, "agent", None)
    config = getattr(agent, "voice_config", None) if agent else None
    return config or {}


def _duration(seconds: int):
    """
    Seconds as the protobuf Duration the SIP request expects.

    Imported lazily so that importing this module does not depend on the
    protobuf runtime being importable at module level — the channel registry
    imports it on every process start, including ones with no telephony.
    """
    from google.protobuf.duration_pb2 import Duration

    return Duration(seconds=int(seconds))
