"""
Voice Agent Platform — Agent Test Routes

The problem: an owner sets up Amma's 9pm reminder and has no way to know what
she will hear, or whether the WhatsApp will arrive, until 21:00 — when it is
her evening that finds out it was wrong.

Two ways to find out now, from the dashboard:

    POST /api/v1/agents/{id}/test-call   hear the reminder call in the browser
    POST /api/v1/agents/{id}/test-send   send one reminder through one channel

Both use a real reminder the owner picks, so the wording, the language and the
voice are exactly what the person would get. Both are tests in one strict
sense: nothing is written. No delivery row, no attempt counted, no reminder
closed. A test "yes, I took it" must never tick the real one.

The test call needs no phone line. The browser joins a LiveKit room and the
reminder agent rings it there, so the voice can be heard before the carrier
has handed over a number.
"""

import json
import uuid
from datetime import timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.config import get_settings
from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user
from app.models.admin_user import AdminUser
from app.models.agent import Agent
from app.models.occurrence import Occurrence
from app.models.reminder import Reminder
from app.routes.reminders import _require_agent
from app.services import message_builder
from app.services.call_style import read_call_style
from app.services.channels import build_channels, readiness
from app.services.channels.voice import _http_url
from app.services.timekeeping import to_local, utcnow

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Agent tests"])

# The channels an owner can test-send through. SMS is left out because it has
# no adapter yet, and a test of something that cannot send says nothing.
TestChannel = Literal["call", "whatsapp", "email"]


class TestCallRequest(BaseModel):
    reminder_id: UUID


class TestCallResponse(BaseModel):
    token: str
    room: str
    livekit_url: str
    language: str
    opening: str = Field(description="The first sentence the agent will say.")


class TestSendRequest(BaseModel):
    reminder_id: UUID
    channel: TestChannel


class TestSendResponse(BaseModel):
    status: str  # "sent" | "failed" | "skipped"
    channel: str
    recipient: str | None = None
    detail: str | None = None


async def _load_reminder(agent: Agent, reminder_id: UUID, db: AsyncSession) -> Reminder:
    """A live reminder on this agent, with everything a message is built from."""
    if agent.type not in ("nudge", "vasool"):
        raise HTTPException(status_code=400, detail="Only reminder agents can be tested here.")

    result = await db.execute(
        select(Reminder)
        .where(
            Reminder.id == reminder_id,
            Reminder.agent_id == agent.id,
            Reminder.deleted_at.is_(None),
        )
        .options(
            joinedload(Reminder.person),
            joinedload(Reminder.invoice),
            joinedload(Reminder.agent).joinedload(Agent.account),
        )
    )
    reminder = result.unique().scalar_one_or_none()
    if reminder is None:
        raise HTTPException(status_code=404, detail="Reminder not found")
    return reminder


async def _test_occurrence(reminder: Reminder, db: AsyncSession) -> Occurrence:
    """
    A stand-in for one moment of this reminder, never saved.

    Copies the next real occurrence's wording inputs (how many days before an
    expiry, how firm a payment chase is) so the test says what the real one
    will say. It gets its own id so that a link in a test email cannot close
    the real reminder, and it is never attached to the reminder object, so
    the session has no way to save it by accident.
    """
    result = await db.execute(
        select(Occurrence)
        .where(Occurrence.reminder_id == reminder.id, Occurrence.status == "scheduled")
        .order_by(Occurrence.due_at)
        .limit(1)
    )
    upcoming = result.scalar_one_or_none()

    now = utcnow()
    tz = reminder.person.timezone if reminder.person else reminder.timezone
    return Occurrence(
        id=uuid.uuid4(),
        reminder_id=reminder.id,
        due_at=now,
        local_due_at=to_local(now, tz),
        offset_days=upcoming.offset_days if upcoming else None,
        tone=upcoming.tone if upcoming else None,
        attempt_no=0,
        attempts_made=0,
        status="claimed",
    )


@router.post(
    "/agents/{agent_id}/test-call",
    response_model=TestCallResponse,
    summary="Hear a reminder call in the browser",
)
async def test_call(
    payload: TestCallRequest,
    agent_id: UUID = Path(...),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    reminder = await _load_reminder(agent, payload.reminder_id, db)
    occurrence = await _test_occurrence(reminder, db)
    person = reminder.person
    settings = get_settings()

    # Same call style a real call uses, so the owner hears their own opening.
    script = message_builder.build_spoken(
        reminder=reminder,
        person=person,
        occurrence=occurrence,
        call_style=read_call_style(agent.voice_config),
    )

    # "nudge-" so the restaurant worker turns the room down (see request_fnc in
    # livekit_agent.py), and "test" so it is obvious in the LiveKit logs.
    room = f"nudge-test-{occurrence.id.hex[:12]}"
    metadata = json.dumps(
        {
            "kind": "reminder_call",
            "test": True,
            "occurrence_id": str(occurrence.id),
            "reminder_id": str(reminder.id),
            "person_id": str(person.id),
            "person_name": person.name,
            "business_name": (
                message_builder.business_name(reminder)
                if reminder.invoice is not None
                else None
            ),
            "language": script.language,
            "opening": script.opening,
            "facts": script.facts,
            "confirm_done": script.confirm_done,
            "confirm_snooze": script.confirm_snooze,
            "voice_config": agent.voice_config or {},
        },
        ensure_ascii=False,
    )

    try:
        from livekit import api
    except ImportError:  # pragma: no cover - the package is a dependency
        raise HTTPException(status_code=500, detail="LiveKit is not installed on the server.")

    lkapi = api.LiveKitAPI(
        url=_http_url(settings.LIVEKIT_URL),
        api_key=settings.LIVEKIT_API_KEY,
        api_secret=settings.LIVEKIT_API_SECRET,
    )
    try:
        await lkapi.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                agent_name=settings.CALL_AGENT_NAME, room=room, metadata=metadata
            )
        )
    except Exception as exc:
        logger.error("test_call_dispatch_failed", agent_id=str(agent.id), error=str(exc))
        raise HTTPException(
            status_code=502,
            detail=(
                "Could not reach the call server to start the test. Check that LiveKit "
                "and the reminder worker (python -m app.reminder_agent dev) are running."
            ),
        )
    finally:
        await lkapi.aclose()

    token = (
        api.AccessToken(api_key=settings.LIVEKIT_API_KEY, api_secret=settings.LIVEKIT_API_SECRET)
        .with_identity(f"tester-{current_user.id.hex[:8]}-{uuid.uuid4().hex[:4]}")
        .with_name(f"Test as {person.name}")
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .with_ttl(timedelta(minutes=10))
        .to_jwt()
    )

    logger.info(
        "test_call_started",
        agent_id=str(agent.id),
        reminder_id=str(reminder.id),
        room=room,
        language=script.language,
    )
    return TestCallResponse(
        token=token,
        room=room,
        livekit_url=settings.LIVEKIT_PUBLIC_URL or settings.LIVEKIT_URL,
        language=script.language,
        opening=script.opening,
    )


@router.post(
    "/agents/{agent_id}/test-send",
    response_model=TestSendResponse,
    summary="Send one test reminder through one channel",
)
async def test_send(
    payload: TestSendRequest,
    agent_id: UUID = Path(...),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    reminder = await _load_reminder(agent, payload.reminder_id, db)
    occurrence = await _test_occurrence(reminder, db)
    person = reminder.person
    channel_name = payload.channel

    channel = build_channels()[channel_name]

    # The same three checks the engine makes before a real send, so a test
    # that passes means the real one would get this far too.
    ready, reason = readiness(channel, reminder)
    if not ready:
        return TestSendResponse(status="skipped", channel=channel_name, detail=reason)
    address = person.address_for(channel_name)
    if not address:
        return TestSendResponse(
            status="skipped",
            channel=channel_name,
            detail=f"{person.name} has no {channel_name} address on file.",
        )

    message = message_builder.build(
        reminder=reminder, person=person, occurrence=occurrence, channel=channel_name
    )
    # Marked as a test where the wording is ours to change. A WhatsApp template
    # and a phone call have no subject line, so those go out exactly as the
    # real one would.
    message = message_builder.Message(subject=f"[Test] {message.subject}", body=message.body)

    result = await channel.send(person=person, reminder=reminder, occurrence=occurrence, message=message)

    # Deliberately nothing written: no Delivery row, no attempt counted. The
    # agenda and the delivery log show what happened to Amma, not to tests.
    logger.info(
        "test_send",
        agent_id=str(agent.id),
        reminder_id=str(reminder.id),
        channel=channel_name,
        status=result.status,
    )
    return TestSendResponse(
        status=result.status,
        channel=channel_name,
        recipient=result.recipient or address,
        detail=result.error,
    )
