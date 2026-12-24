"""
Voice Agent Platform — Route for the AI instruction builder.

The problem: an owner facing four empty boxes ("tone", "opening sentence",
"who is calling", "extra facts") does not know what to write. This route lets
the dashboard run a short interview instead: what the platform already knows
about the agent's reminders is said back, the owner answers a few questions,
and the boxes come back filled.

One request is one turn. The dashboard keeps the conversation and sends it
each time; nothing about the interview is stored. Nothing is saved to the
agent either: the proposal goes back to the dashboard, the owner looks at it,
and saves through the normal agent update, which checks it again.

The interview itself (prompt, tool, checks) is app/services/instruction_builder.py.
"""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user
from app.models.admin_user import AdminUser
from app.models.reminder import Reminder
from app.routes.reminders import _require_agent
from app.services.call_style import validate_call_style
from app.services.deepseek_client import DeepSeekClient
from app.services.instruction_builder import (
    MAX_REMINDERS_IN_CONTEXT,
    AgentFacts,
    ReminderFact,
    describe_schedule,
    run_turn,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Agent instruction builder"])


class BuilderMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class BuilderTurnRequest(BaseModel):
    history: list[BuilderMessage] = Field(
        default_factory=list,
        max_length=60,
        description="The conversation so far. Empty to start.",
    )
    proposal: dict | None = Field(
        default=None,
        description="The proposal currently shown, so a change request edits it.",
    )


class BuilderTurnResponse(BaseModel):
    reply: str = Field(description="What the builder says next: a question or a summary.")
    proposal: dict | None = Field(
        default=None,
        description="Filled call style boxes, already checked. Not saved.",
    )


@router.post(
    "/agents/{agent_id}/instruction-builder",
    response_model=BuilderTurnResponse,
    summary="One turn of the AI instruction builder",
)
async def instruction_builder_turn(
    payload: BuilderTurnRequest,
    agent_id: UUID = Path(...),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    if agent.type not in ("nudge", "vasool"):
        raise HTTPException(
            status_code=400, detail="The instruction builder is for reminder agents."
        )

    result = await db.execute(
        select(Reminder)
        .where(Reminder.agent_id == agent.id, Reminder.deleted_at.is_(None))
        .options(joinedload(Reminder.person))
        .order_by(Reminder.created_at)
        .limit(MAX_REMINDERS_IN_CONTEXT + 1)
    )
    reminders = result.unique().scalars().all()

    current_style = (agent.voice_config or {}).get("call_style") or {}
    facts = AgentFacts(
        agent_name=agent.name,
        agent_type=agent.type,
        reminders=[
            ReminderFact(
                person_name=r.person.name if r.person else "someone",
                language=(r.person.language if r.person else "english") or "english",
                title=r.title,
                category=r.category,
                when=describe_schedule(r.schedule_kind, r.rrule, r.time_of_day, r.due_date),
                notes=(r.notes or "").strip()[:300],
            )
            for r in reminders
        ],
        current_style=current_style if isinstance(current_style, dict) else {},
    )

    # The proposal comes back from the dashboard, so it is checked like any
    # other input. A bad one is ignored rather than refused: the interview
    # can carry on without it.
    shown = None
    if payload.proposal:
        try:
            shown = validate_call_style(payload.proposal)
        except ValueError:
            shown = None

    try:
        turn = await run_turn(
            DeepSeekClient(),
            facts,
            [m.model_dump() for m in payload.history],
            shown,
        )
    except Exception as exc:  # noqa: BLE001 - any failure here is "AI not reachable" to the owner
        logger.error("instruction_builder_failed", agent_id=str(agent.id), error=str(exc))
        raise HTTPException(
            status_code=502,
            detail="The AI helper could not be reached. Please try again in a moment.",
        )

    proposal = turn.proposal
    if proposal is not None and agent.type == "vasool":
        # A payment call's opening is fixed (who is owed, how much).
        proposal.pop("openings", None)

    logger.info(
        "instruction_builder_turn",
        agent_id=str(agent.id),
        turns=len(payload.history),
        proposed=proposal is not None,
    )
    return BuilderTurnResponse(reply=turn.reply, proposal=proposal)
