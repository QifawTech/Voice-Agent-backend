"""
Voice Agent Platform — WhatsApp template status and message preview

The problem: an owner cannot see what WhatsApp will say until it has said it.

They set up a passport reminder and find out nine months later what the
message looked like, or that it never went because the template was not
approved. These routes show it before anything is sent:

    GET  /agents/{id}/whatsapp-templates          every template, our wording,
                                                  Meta's status for this account
    POST /agents/{id}/whatsapp-templates/sync     re-read statuses from Meta
                                                  (read-only at Meta)
    POST /agents/{id}/reminders/whatsapp-preview  what an unsaved reminder
                                                  would send, per stage
    GET  /agents/{id}/reminders/{rid}/whatsapp-preview   the same, saved
    GET  /whatsapp-templates/submission           the JSON we would submit,
                                                  for review; nothing is sent

The preview calls resolve_template, the same function delivery calls. It
never sends anything and never writes a row.
"""

import uuid as uuid_mod
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user
from app.models.admin_user import AdminUser
from app.models.agent import Agent
from app.models.occurrence import Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.routes.reminders import _require_agent
from app.schemas.reminder import ReminderCreate
from app.services import occurrence_generator, whatsapp_approvals
from app.services.channel_settings import resolve
from app.services.whatsapp_approvals import ApprovalBook, SyncError, load_book, sync_state
from app.services.whatsapp_preferences import allow_marketing, with_allow_marketing
from app.services.whatsapp_resolver import (
    candidates,
    prepared_message,
    resolve_template,
    values_for,
)
from app.services.whatsapp_templates import (
    LANGUAGE_NAMES,
    PREPARED_LANGUAGES,
    SUBMISSION_SET,
    TEMPLATES,
    lint,
    meta_language,
    submission_payload,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/api/v1", tags=["WhatsApp templates"])

_STAGES = ("advance", "due", "overdue")


async def _whatsapp_for(agent: Agent, db: AsyncSession):
    """(settings or None, why not set up, approvals book) for this agent."""
    resolved = resolve("whatsapp", agent)
    if not resolved.ready:
        return None, resolved.reason, ApprovalBook.assumed()
    wa = resolved.settings
    book = await load_book(db, wa.business_account_id)
    return wa, None, book


def _book_view(book: ApprovalBook, agent: Agent | None = None) -> dict:
    return {
        "approval_source": book.source,
        "checked_with_meta_at": book.synced_at,
        "approval_note": book.describe(),
        # Still used when stale; the dashboard says so and offers a refresh.
        "approvals_stale": book.is_stale(),
        "allow_marketing": allow_marketing(agent),
    }


async def _rejected_reasons(db: AsyncSession, waba: str | None) -> dict[tuple[str, str], str]:
    """Meta's rejection (or our 'refused at send') reason per template."""
    if not waba:
        return {}
    from app.models.whatsapp_template_status import WhatsAppTemplateStatus

    rows = (
        await db.execute(
            select(WhatsAppTemplateStatus).where(
                WhatsAppTemplateStatus.business_account_id == waba,
                WhatsAppTemplateStatus.rejected_reason.is_not(None),
            )
        )
    ).scalars().all()
    return {(r.name, r.language): r.rejected_reason for r in rows}


# ------------------------------------------------------------------ status


@router.get(
    "/agents/{agent_id}/whatsapp-templates",
    summary="WhatsApp templates and their approval",
)
async def list_templates(
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    wa, setup_reason, book = await _whatsapp_for(agent, db)
    reasons = await _rejected_reasons(db, wa.business_account_id if wa else None)

    def live_reason(name: str, lang: str) -> str | None:
        return reasons.get((name, lang))

    rows = []
    for name, spec in TEMPLATES.items():
        for lang in PREPARED_LANGUAGES:
            text = spec.texts.get(lang)
            if text is None and book.live(name, lang) is None:
                continue
            live = book.live(name, lang)
            marketing = bool(live and (live.category or "").upper() == "MARKETING")
            rows.append(
                {
                    "name": name,
                    "language": lang,
                    "language_name": LANGUAGE_NAMES[lang],
                    "intents": list(spec.intents),
                    "stages": list(spec.stages),
                    "part_of_submission": spec.submit,
                    "prepared_body": text.body if text else None,
                    "prepared_buttons": list(text.buttons) if text else [],
                    "policy_problems": lint(spec, lang) if text else [],
                    "meta_status": live.status if live else "NOT_SUBMITTED",
                    "meta_category": live.category if live else None,
                    "meta_body": live.body if live else None,
                    "meta_rejected_reason": live_reason(name, lang),
                    "usable": bool(
                        live
                        and live.status == "APPROVED"
                        and spec.sendable
                        and (not marketing or allow_marketing(agent))
                    ),
                    "held_back_as_marketing": bool(
                        live and live.status == "APPROVED" and marketing and not allow_marketing(agent)
                    ),
                }
            )
    waba = wa.business_account_id if wa else None
    return {
        "whatsapp_ready": wa is not None,
        "setup_note": setup_reason,
        "business_account_id": waba,
        **_book_view(book, agent),
        "sync": await sync_state(db, waba),
        "templates": rows,
    }


@router.post(
    "/agents/{agent_id}/whatsapp-templates/sync",
    summary="Re-read template approvals from Meta (read-only at Meta)",
)
async def sync_templates(
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    resolved = resolve("whatsapp", agent)
    if not resolved.ready:
        raise HTTPException(status_code=409, detail=resolved.reason)
    wa = resolved.settings
    if not wa.business_account_id:
        raise HTTPException(
            status_code=409,
            detail=(
                "Add the WhatsApp Business Account ID first (Agent config, or "
                "WHATSAPP_BUSINESS_ACCOUNT_ID). Templates are approved per account."
            ),
        )
    try:
        # A failure keeps the last good statuses and records the error.
        report = await whatsapp_approvals.sync_and_record(
            db,
            business_account_id=wa.business_account_id,
            access_token=wa.access_token,
            api_version=wa.api_version,
            timeout=wa.timeout,
            trigger="manual",
        )
    except SyncError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"{exc} The last good statuses are kept and still used.",
        ) from exc
    return {
        "business_account_id": report.business_account_id,
        "templates": report.templates,
        "approved": report.approved,
        "checked_with_meta_at": report.synced_at,
    }


class TemplateSettings(BaseModel):
    allow_marketing: bool = Field(
        description=(
            "Use templates Meta has filed as MARKETING. Off by default: a "
            "reminder must not become a marketing message without the owner "
            "deciding it."
        )
    )


@router.put(
    "/agents/{agent_id}/whatsapp-templates/settings",
    summary="What this agent allows on WhatsApp",
)
async def update_template_settings(
    agent_id: UUID,
    payload: TemplateSettings,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    agent.voice_config = with_allow_marketing(agent.voice_config, payload.allow_marketing)
    await db.commit()
    logger.info(
        "whatsapp_marketing_setting_changed",
        agent_id=str(agent_id),
        allow_marketing=payload.allow_marketing,
        by=str(current_user.id),
    )
    return {"allow_marketing": allow_marketing(agent)}


@router.get(
    "/whatsapp-templates/submission",
    summary="The template JSON prepared for Meta, for review only",
)
async def submission(
    language: str | None = Query(default=None, description="en or ta; both if omitted"),
    current_user: AdminUser = Depends(get_current_user),
):
    languages = [language] if language else list(PREPARED_LANGUAGES)
    unknown = [l for l in languages if l not in PREPARED_LANGUAGES]
    if unknown:
        raise HTTPException(status_code=422, detail=f"No wording prepared for {unknown}.")
    items = [
        {
            "payload": submission_payload(TEMPLATES[name], lang),
            "policy_problems": lint(TEMPLATES[name], lang),
        }
        for lang in languages
        for name in SUBMISSION_SET
    ]
    return {
        "note": "Prepared for review. Nothing here has been submitted to Meta.",
        "count": len(items),
        "templates": items,
    }


# ----------------------------------------------------------------- preview


class ReminderPreviewRequest(ReminderCreate):
    """A reminder as the form holds it, before it is saved."""

    # A preview can be asked for before a person is chosen.
    person_id: UUID | None = None
    # Preview in another language than the person's ("english", "tamil").
    language: str | None = Field(default=None, max_length=20)


def _stage_view(resolution, spec_moment, wanted: str, reminder) -> dict:
    message = resolution.message
    names = candidates(resolution.intent, resolution.stage)
    view = {
        "stage": resolution.stage,
        "sends_at_local": spec_moment.local_due_at,
        "event_date": resolution.values.get("date"),
        # Why the reminder came (the blank in renewal and expiry templates),
        # and whether it is the user's words or a default.
        "why_this_reminder": resolution.values.get("reason"),
        "why_source": resolution.reason_source,
        "sendable": message is not None,
        "reason": resolution.reason,
        "warnings": resolution.warnings,
        "tried": resolution.tried,
        "template": None,
        "language": None,
        "category": None,
        "message": None,
        "buttons": [],
        "params": {},
        "prepared": prepared_message(
            names[0], wanted, values_for(reminder, spec_moment, wanted), spec_moment
        )
        if names
        else None,
    }
    if message is not None:
        text = TEMPLATES[message.name].texts.get(message.language)
        keys = text.params if text else ()
        view.update(
            template=message.name,
            language=message.language,
            category=message.category,
            message=message.preview(),
            buttons=list(message.buttons),
            params=dict(zip(keys, message.params)),
        )
    return view


def _preview(person, reminder, moments, book, language=None, marketing_ok=False) -> list[dict]:
    wanted = meta_language(language) if language else meta_language(person.language)
    views = []
    for stage in _STAGES:
        moment = next((m for m in moments if (m.stage or "due") == stage), None)
        if moment is None:
            continue
        resolution = resolve_template(
            person=person, reminder=reminder, occurrence=moment, book=book, language=wanted,
            allow_marketing=marketing_ok,
        )
        views.append(_stage_view(resolution, moment, wanted, reminder))
    return views


@router.post(
    "/agents/{agent_id}/reminders/whatsapp-preview",
    summary="Preview the WhatsApp messages an unsaved reminder would send",
)
async def preview_draft(
    agent_id: UUID,
    payload: ReminderPreviewRequest,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    person = None
    if payload.person_id is not None:
        person = (
            await db.execute(
                select(Person).where(Person.id == payload.person_id, Person.agent_id == agent_id)
            )
        ).scalar_one_or_none()
        if person is None:
            raise HTTPException(status_code=404, detail="That person is not on this agent.")
    if person is None:
        # Never added to the session: nothing here is saved.
        person = Person(name="there", language=payload.language or "english", timezone="Asia/Kolkata")

    # A reminder that exists only in memory. It is never added to the session,
    # so nothing here can be written.
    reminder = Reminder(
        id=uuid_mod.uuid4(),
        agent_id=agent_id,
        title=payload.title,
        category=payload.category,
        notes=payload.notes,
        intent=payload.intent,
        amount=payload.amount,
        currency=payload.currency,
        reason=payload.reason,
        instructions=payload.instructions,
        preset_id=payload.preset_id,
        schedule_kind=payload.schedule_kind,
        rrule=payload.rrule,
        due_date=payload.due_date,
        warn_before_days=payload.warn_before_days or [],
        follow_up_days=payload.follow_up_days,
        lead_minutes=payload.lead_minutes,
        time_of_day=payload.time_of_day,
        timezone=payload.timezone or person.timezone or "Asia/Kolkata",
    )
    try:
        specs = occurrence_generator.generate(reminder, horizon_days=400)
    except occurrence_generator.InvalidSchedule as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    moments = [
        Occurrence(
            id=uuid_mod.uuid4(),
            due_at=s.due_at,
            local_due_at=s.local_due_at,
            offset_days=s.offset_days,
            stage=s.stage,
            anchor_date=s.anchor_date,
            status="scheduled",
        )
        for s in specs
    ]

    wa, setup_reason, book = await _whatsapp_for(agent, db)
    stages = _preview(person, reminder, moments, book, payload.language, allow_marketing(agent))
    return {
        "whatsapp_ready": wa is not None,
        "setup_note": setup_reason,
        **_book_view(book, agent),
        "schedule": occurrence_generator.describe(reminder),
        "nothing_scheduled": not moments,
        "stages": stages,
        "note": "Preview only. Nothing has been sent or saved.",
    }


@router.get(
    "/agents/{agent_id}/reminders/{reminder_id}/whatsapp-preview",
    summary="Preview the WhatsApp messages a saved reminder will send",
)
async def preview_saved(
    agent_id: UUID,
    reminder_id: UUID,
    language: str | None = Query(default=None, max_length=20),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    reminder = (
        await db.execute(
            select(Reminder)
            .options(selectinload(Reminder.invoice))
            .where(
                Reminder.id == reminder_id,
                Reminder.agent_id == agent_id,
                Reminder.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if reminder is None:
        raise HTTPException(status_code=404, detail="Reminder not found")
    person = (
        await db.execute(select(Person).where(Person.id == reminder.person_id))
    ).scalar_one()
    moments = (
        await db.execute(
            select(Occurrence)
            .where(
                Occurrence.reminder_id == reminder.id,
                Occurrence.status == "scheduled",
                Occurrence.due_at >= datetime.now(timezone.utc),
            )
            .order_by(Occurrence.due_at)
            .limit(500)
        )
    ).scalars().all()
    wa, setup_reason, book = await _whatsapp_for(agent, db)
    return {
        "whatsapp_ready": wa is not None,
        "setup_note": setup_reason,
        **_book_view(book, agent),
        "schedule": occurrence_generator.describe(reminder),
        "nothing_scheduled": not moments,
        "stages": _preview(person, reminder, moments, book, language, allow_marketing(agent)),
        "note": "Preview only. Nothing has been sent.",
    }
