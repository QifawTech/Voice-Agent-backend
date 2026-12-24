"""
Voice Agent Platform — Reminder Engine Routes

The smallest surface that makes the engine usable and provable:

    POST   /api/v1/agents                                   create an agent
    GET    /api/v1/agents                                    list mine
    DELETE /api/v1/agents/{id}                               delete one (keeps history)
    POST   /api/v1/agents/{id}/people                        add a recipient
    GET    /api/v1/agents/{id}/people
    POST   /api/v1/agents/{id}/reminders                     create a reminder
    GET    /api/v1/agents/{id}/reminders
    GET    /api/v1/agents/{id}/agenda                        Overdue / Today / ...
    POST   /api/v1/agents/{id}/reminders/{rid}/send-now      the test button
    POST   /api/v1/occurrences/{id}/done                     from the dashboard
    POST   /api/v1/occurrences/{id}/snooze
    GET    /api/v1/r/{id}/done?t=...                         from an email, no login
    GET    /api/v1/r/{id}/snooze?t=...

The last two are the only public routes in this file, and they are public by
necessity: the person answering a reminder may be an 82-year-old with a basic
phone who will never have an account here. Their authority comes from an HMAC
in the link rather than from a session — see services/answer_tokens.py.

The test button exists because of a line in the plan worth taking literally:
nobody trusts a reminder system until they have heard it fire once.
"""

import re
from datetime import timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user
from app.models.admin_user import AdminUser
from app.models.agent import Agent
from app.models.delivery import Delivery
from app.models.occurrence import Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.schemas.reminder import (
    AgendaItem,
    AgendaResponse,
    AgentCreate,
    AgentDeleted,
    AgentResponse,
    AgentUpdate,
    AnswerResponse,
    OccurrenceResponse,
    PersonCreate,
    PersonResponse,
    PersonUpdate,
    ReminderCreate,
    ReminderCreated,
    ReminderResponse,
    ReminderUpdate,
    ReminderUpdated,
    SnoozeRequest,
    check_schedule,
)
from app.services import occurrence_generator
from app.services.occurrence_generator import normalise_follow_up_days
from app.services.reminder_intents import DEFAULT_CURRENCY, INTENTS, SUGGESTED_CATEGORIES
from app.services.reminder_presets import PRESETS
from app.services import phone_lines
from app.services.agent_retirement import retire_agent
from app.services.plans import PlanLimitError, check_can_switch_on
from app.services.answer_tokens import verify_token
from app.services.call_style import validate_call_style
from app.services.tap_replies import validate_tap_replies
from app.services.reminder_engine import ReminderEngine
from app.services.timekeeping import to_local, utcnow

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Reminders"])


def _get_engine() -> ReminderEngine:
    return ReminderEngine()


# ----------------------------------------------------------------
# Scoping
# ----------------------------------------------------------------


async def _require_agent(
    agent_id: UUID, current_user: AdminUser, db: AsyncSession
) -> Agent:
    """
    Load an agent, enforcing that the caller may see it.

    A super admin (account_id is NULL) may reach any account's agents; everyone
    else is confined to their own. Returning 404 rather than 403 for someone
    else's agent is deliberate: a 403 confirms the id exists.
    """
    # A deleted agent is treated as absent everywhere, the same way a deleted
    # reminder is. That is what stops PATCH is_active=true from quietly
    # bringing one back, and every page from showing it.
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.deleted_at.is_(None))
    )
    agent = result.scalar_one_or_none()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    if current_user.role != "super_admin" and agent.account_id != current_user.account_id:
        raise HTTPException(status_code=404, detail="Agent not found")

    return agent


async def _require_reminder(
    agent_id: UUID, reminder_id: UUID, db: AsyncSession
) -> Reminder:
    """
    Load a reminder that belongs to this agent and has not been deleted.

    Call after _require_agent, which is what checks the caller may see this
    agent at all. A deleted reminder is treated as absent rather than as
    something to be revived: undeleting is not a feature, and quietly editing
    a deleted rule back into existence would be a surprising way to get one.
    """
    result = await db.execute(
        select(Reminder).where(
            Reminder.id == reminder_id,
            Reminder.agent_id == agent_id,
            Reminder.deleted_at.is_(None),
        )
    )
    reminder = result.scalar_one_or_none()
    if reminder is None:
        raise HTTPException(status_code=404, detail="Reminder not found")
    return reminder


async def _require_occurrence(
    occurrence_id: UUID, current_user: AdminUser, db: AsyncSession
) -> Occurrence:
    result = await db.execute(
        select(Occurrence)
        .options(joinedload(Occurrence.reminder).joinedload(Reminder.agent))
        .where(Occurrence.id == occurrence_id)
    )
    occurrence = result.unique().scalar_one_or_none()
    if occurrence is None:
        raise HTTPException(status_code=404, detail="Reminder occurrence not found")

    agent = occurrence.reminder.agent
    if current_user.role != "super_admin" and agent.account_id != current_user.account_id:
        raise HTTPException(status_code=404, detail="Reminder occurrence not found")

    return occurrence


def _slugify(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return cleaned[:100] or "agent"


# ----------------------------------------------------------------
# Agents
# ----------------------------------------------------------------


def _checked_voice_config(voice_config: dict | None) -> dict | None:
    """
    Check the owner's call style before it is saved.

    A 422 with one plain sentence ("The tamil opening must include
    {reminder}…"), which the dashboard shows as it is. Done here rather than
    in the schema because pydantic's own error is a list the dashboard would
    have to pick apart.
    """
    if not voice_config:
        return voice_config
    checked = dict(voice_config)
    try:
        if "call_style" in checked:
            checked["call_style"] = validate_call_style(checked["call_style"])
        # The WhatsApp replies after a tap. Same rule: refuse a bad one with a
        # sentence, at save time, rather than send it to Amma at 21:00.
        if "tap_replies" in checked:
            checked["tap_replies"] = validate_tap_replies(checked["tap_replies"])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return checked


@router.post(
    "/agents",
    response_model=AgentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Agent",
    description=(
        "One job the voice engine does for this account: answer the phone for a "
        "restaurant, ring you about your bills, or chase your customers."
    ),
)
async def create_agent(
    payload: AgentCreate,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.account_id is None:
        raise HTTPException(
            status_code=409,
            detail=(
                "This login is not attached to an account, so it has nowhere to "
                "put an agent. Log in as an account's admin."
            ),
        )

    # The plan decides how many agents may run at once. A new agent starts
    # switched on, so it must fit. See app/services/plans.py.
    try:
        await check_can_switch_on(db, current_user.account_id, payload.type)
    except PlanLimitError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    agent = Agent(
        account_id=current_user.account_id,
        type=payload.type,
        name=payload.name,
        slug=payload.slug or _slugify(payload.name),
        voice_config=_checked_voice_config(payload.voice_config) or {},
    )
    db.add(agent)

    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail=(
                f"This account already has an agent with the slug "
                f"'{agent.slug}'. Give this one a different name or slug."
            ),
        )

    await db.refresh(agent)
    logger.info(
        "agent_created",
        agent_id=str(agent.id),
        type=agent.type,
        account_id=str(agent.account_id),
    )
    return agent


@router.get(
    "/agents",
    response_model=list[AgentResponse],
    summary="List Agents",
)
async def list_agents(
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    query = select(Agent).where(Agent.deleted_at.is_(None)).order_by(Agent.created_at)
    if current_user.role != "super_admin":
        query = query.where(Agent.account_id == current_user.account_id)
    result = await db.execute(query)
    return list(result.scalars().all())


@router.patch(
    "/agents/{agent_id}",
    response_model=AgentResponse,
    summary="Edit Agent",
    description=(
        "Renames an agent, swaps its voice settings, or switches it off. "
        "Switching one back on is refused (409) if the account's plan already "
        "has as many agents switched on as it allows. "
        "Switching an agent off stops every reminder on it being claimed, "
        "without touching the occurrences themselves, so switching it back on "
        "resumes rather than restarts.\n\n"
        "Type and slug cannot be changed: the type decides which generator "
        "writes the occurrences, and the slug is in the URL of every link to "
        "this agent."
    ),
)
async def update_agent(
    agent_id: UUID,
    payload: AgentUpdate,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)

    changes = payload.model_dump(exclude_unset=True)
    # Switching an agent back on must fit the plan ("switch any time":
    # switching off always works, switching on needs a free slot).
    if changes.get("is_active") is True and not agent.is_active:
        try:
            await check_can_switch_on(db, agent.account_id, agent.type, exclude_agent_id=agent.id)
        except PlanLimitError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    if "voice_config" in changes:
        changes["voice_config"] = _checked_voice_config(changes["voice_config"])
    for field, value in changes.items():
        setattr(agent, field, value)

    await db.commit()
    await db.refresh(agent)

    logger.info(
        "agent_updated",
        agent_id=str(agent.id),
        fields=sorted(changes.keys()),
        is_active=agent.is_active,
    )
    return agent


@router.delete(
    "/agents/{agent_id}",
    response_model=AgentDeleted,
    summary="Delete Agent",
    description=(
        "Removes an agent from the dashboard and stops everything it would "
        "still send: waiting reminders and payment chases are cancelled with a "
        "reason. Its saved WhatsApp, email and calling details are erased. "
        "What already happened — sent, answered, missed, paid — is kept, so "
        "the history stays true. There is no undo."
    ),
)
async def delete_agent(
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    name, slug = agent.name, agent.slug

    result = await retire_agent(db, agent, now=utcnow())
    await db.commit()
    # Its own phone line, if it had one, is removed from the call server only
    # now that the delete is committed.
    for trunk_id in result.lines_to_remove:
        await phone_lines.unregister(trunk_id)

    logger.info(
        "agent_deleted",
        agent_id=str(agent_id),
        slug=slug,
        type=agent.type,
        cancelled=result.cancelled,
        settings_erased=result.settings_erased,
        by=str(current_user.id),
    )
    return AgentDeleted(
        id=agent_id,
        name=name,
        cancelled=result.cancelled,
    )


# ----------------------------------------------------------------
# People
# ----------------------------------------------------------------


@router.post(
    "/agents/{agent_id}/people",
    response_model=PersonResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add A Person",
    description=(
        "Someone who receives reminders — the account holder, or a parent who "
        "will never touch an app. Consent is recorded with the identity of "
        "whoever confirmed it."
    ),
)
async def create_person(
    agent_id: UUID,
    payload: PersonCreate,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(agent_id, current_user, db)

    person = Person(
        agent_id=agent_id,
        name=payload.name,
        is_account_holder=payload.is_account_holder,
        phone=payload.phone,
        whatsapp=payload.whatsapp,
        email=payload.email,
        language=payload.language,
        timezone=payload.timezone,
        quiet_hours_start=payload.quiet_hours_start,
        quiet_hours_end=payload.quiet_hours_end,
        # Stamped server-side from the authenticated caller. A consent record
        # the client could fill in itself would not be worth storing.
        consent_confirmed_at=utcnow(),
        consent_confirmed_by=f"{current_user.email} ({current_user.id})",
    )
    db.add(person)
    await db.flush()
    await db.refresh(person)

    logger.info(
        "person_created",
        person_id=str(person.id),
        agent_id=str(agent_id),
        confirmed_by=str(current_user.id),
    )
    return person


@router.get(
    "/agents/{agent_id}/people",
    response_model=list[PersonResponse],
    summary="List People",
)
async def list_people(
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(agent_id, current_user, db)
    result = await db.execute(
        select(Person).where(Person.agent_id == agent_id).order_by(Person.name)
    )
    return list(result.scalars().all())


@router.patch(
    "/agents/{agent_id}/people/{person_id}",
    response_model=PersonResponse,
    summary="Edit Person",
    description=(
        "Corrects someone's details — a mistyped phone number, a move to a "
        "different timezone, the wrong language.\n\n"
        "Consent and opt-out are not editable here. Consent is a record of "
        "something that happened, with a time and a name against it, not a "
        "checkbox. And a person who said STOP stays stopped: if that could be "
        "undone from this route, one account could get the platform's sending "
        "number reported and take every other account down with it."
    ),
)
async def update_person(
    agent_id: UUID,
    person_id: UUID,
    payload: PersonUpdate,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(agent_id, current_user, db)

    result = await db.execute(
        select(Person).where(Person.id == person_id, Person.agent_id == agent_id)
    )
    person = result.scalar_one_or_none()
    if person is None:
        raise HTTPException(status_code=404, detail="Person not found")

    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        setattr(person, field, value)

    # Checked against the merged person, not the patch: clearing the only
    # email on someone whose ladder is email-only would leave a reminder that
    # can never be delivered, and the failure would not show up until the
    # night it was due.
    if not (person.phone or person.whatsapp or person.email):
        raise HTTPException(
            status_code=422,
            detail=(
                f"{person.name} would be left with no phone, WhatsApp or "
                "email, so no reminder could ever reach them."
            ),
        )

    await db.commit()
    await db.refresh(person)

    logger.info(
        "person_updated",
        person_id=str(person.id),
        fields=sorted(changes.keys()),
    )
    return person


# ----------------------------------------------------------------
# Reminders
# ----------------------------------------------------------------


@router.get(
    "/reminder-catalogue",
    summary="Reminder Catalogue",
    description=(
        "Everything the reminder form needs to build itself: the intents and "
        "which fields each one uses, the suggested categories, and the "
        "use-case presets. The interface draws from this instead of keeping "
        "its own copy, so adding a use case is one line on the server."
    ),
)
async def reminder_catalogue(
    current_user: AdminUser = Depends(get_current_user),
):
    return {
        "intents": [
            {
                "key": i.key,
                "label": i.label,
                "fields": list(i.fields),
                "needs_answer": i.needs_answer,
                "allows_overdue": i.allows_overdue,
            }
            for i in INTENTS.values()
            if i.creatable
        ],
        "categories": list(SUGGESTED_CATEGORIES),
        "schedule_kinds": ["once", "repeating", "expiry"],
        "presets": [p.to_dict() for p in PRESETS],
    }


@router.post(
    "/agents/{agent_id}/reminders",
    response_model=ReminderCreated,
    status_code=status.HTTP_201_CREATED,
    summary="Create Reminder",
    description=(
        "Creates the rule and immediately generates its occurrences, so a "
        "reminder set up at 20:55 for 21:00 fires tonight instead of waiting "
        "for the nightly job. The response reports how many moments the "
        "schedule produced and when the first one is — a schedule that "
        "produced nothing is a setup mistake worth seeing at once."
    ),
)
async def create_reminder(
    agent_id: UUID,
    payload: ReminderCreate,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    engine: ReminderEngine = Depends(_get_engine),
):
    await _require_agent(agent_id, current_user, db)

    result = await db.execute(
        select(Person).where(
            Person.id == payload.person_id, Person.agent_id == agent_id
        )
    )
    person = result.scalar_one_or_none()
    if person is None:
        raise HTTPException(
            status_code=404, detail="That person is not on this agent."
        )
    if not person.is_contactable:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{person.name} opted out on "
                f"{person.opted_out_at:%d %b %Y} and cannot be sent reminders."
            ),
        )

    reminder = Reminder(
        agent_id=agent_id,
        person_id=person.id,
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
        # The person's timezone unless told otherwise: "21:00" means 21:00
        # where the person being reminded is, not where the account holder is.
        timezone=payload.timezone or person.timezone,
        channel_ladder=payload.channel_ladder,
        max_attempts=payload.max_attempts,
        grace_minutes=payload.grace_minutes,
        notify_email=payload.notify_email or current_user.email,
    )
    db.add(reminder)
    await db.flush()
    await db.refresh(reminder)

    # Commit before generating: generate_for opens its own session, and an
    # uncommitted reminder would not be visible to it.
    await db.commit()

    created = await engine.generate_for(reminder)

    next_row = await db.execute(
        select(Occurrence)
        .where(
            Occurrence.reminder_id == reminder.id,
            Occurrence.status == "scheduled",
        )
        .order_by(Occurrence.due_at)
        .limit(1)
    )
    nxt = next_row.scalar_one_or_none()

    logger.info(
        "reminder_created",
        reminder_id=str(reminder.id),
        occurrences=created,
        schedule=occurrence_generator.describe(reminder),
    )

    return ReminderCreated(
        reminder=ReminderResponse.model_validate(reminder),
        schedule=occurrence_generator.describe(reminder),
        occurrences_created=created,
        next_due_at=nxt.due_at if nxt else None,
        next_due_local=nxt.local_due_at if nxt else None,
    )


@router.get(
    "/agents/{agent_id}/reminders",
    response_model=list[ReminderResponse],
    summary="List Reminders",
)
async def list_reminders(
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(agent_id, current_user, db)
    result = await db.execute(
        select(Reminder)
        .where(Reminder.agent_id == agent_id, Reminder.deleted_at.is_(None))
        .order_by(Reminder.created_at.desc())
    )
    return list(result.scalars().all())


@router.patch(
    "/agents/{agent_id}/reminders/{reminder_id}",
    response_model=ReminderUpdated,
    summary="Edit Reminder",
    description=(
        "Changes the rule, and regenerates the future if the schedule moved. "
        "Occurrences already sent, done or missed are history and are never "
        "touched — only moments still waiting are replaced. The response says "
        "how many were dropped and how many took their place, because an edit "
        "that quietly empties the queue looks exactly like one that worked "
        "until the night nobody is reminded."
    ),
)
async def update_reminder(
    agent_id: UUID,
    reminder_id: UUID,
    payload: ReminderUpdate,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    engine: ReminderEngine = Depends(_get_engine),
):
    await _require_agent(agent_id, current_user, db)
    reminder = await _require_reminder(agent_id, reminder_id, db)

    changes = payload.model_dump(exclude_unset=True)
    schedule_changed = payload.touches_schedule()

    if "amount" in changes and changes["amount"] is not None and not (
        changes.get("currency") or reminder.currency
    ):
        changes["currency"] = DEFAULT_CURRENCY

    # Check the schedule the reminder will HAVE, not the handful of fields
    # being sent. A reminder that is an expiry and receives only a new rrule
    # would pass every field validator and then generate nothing at all.
    # An intent change is checked too: follow-ups that fit a bill do not fit
    # a birthday.
    if payload.touches_rules():
        merged_kind = changes.get("schedule_kind", reminder.schedule_kind)
        merged_rrule = changes.get("rrule", reminder.rrule)
        merged_due = changes.get("due_date", reminder.due_date)
        merged_warn = changes.get("warn_before_days", reminder.warn_before_days)
        merged_follow = changes.get("follow_up_days", reminder.follow_up_days)
        merged_lead = changes.get("lead_minutes", reminder.lead_minutes)
        merged_intent = changes.get("intent") or reminder.effective_intent
        try:
            normalised = check_schedule(
                merged_kind,
                merged_rrule,
                merged_due,
                merged_warn,
                follow_up_days=merged_follow,
                lead_minutes=merged_lead,
                intent=merged_intent,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if "warn_before_days" in changes or merged_kind == "expiry":
            changes["warn_before_days"] = normalised or []
        if "follow_up_days" in changes:
            changes["follow_up_days"] = normalise_follow_up_days(merged_follow) or None

    for field, value in changes.items():
        setattr(reminder, field, value)

    cancelled = 0
    created = 0

    if schedule_changed:
        # Drop what has not happened yet and rebuild it. `claimed` is included
        # because a claim is the tick saying "I am about to send this" — if the
        # schedule just moved, that send is no longer wanted. Anything already
        # sent, done, missed, snoozed or cancelled stays exactly as it is.
        now = utcnow()
        doomed = await db.execute(
            select(Occurrence).where(
                Occurrence.reminder_id == reminder.id,
                Occurrence.due_at > now,
                Occurrence.status.in_(["scheduled", "claimed"]),
            )
        )
        for occurrence in doomed.scalars().all():
            await db.delete(occurrence)
            cancelled += 1

        # generated_through is how the nightly top-up knows where it got to.
        # Leaving it where it was would make the top-up skip the window it has
        # just been asked to rebuild.
        reminder.generated_through = None

    await db.commit()
    await db.refresh(reminder)

    if schedule_changed:
        created = await engine.generate_for(reminder)

    next_row = await db.execute(
        select(Occurrence)
        .where(
            Occurrence.reminder_id == reminder.id,
            Occurrence.status == "scheduled",
        )
        .order_by(Occurrence.due_at)
        .limit(1)
    )
    nxt = next_row.scalar_one_or_none()

    logger.info(
        "reminder_updated",
        reminder_id=str(reminder.id),
        fields=sorted(changes.keys()),
        schedule_changed=schedule_changed,
        occurrences_cancelled=cancelled,
        occurrences_created=created,
    )

    return ReminderUpdated(
        reminder=ReminderResponse.model_validate(reminder),
        schedule=occurrence_generator.describe(reminder),
        occurrences_created=created,
        occurrences_cancelled=cancelled,
        schedule_changed=schedule_changed,
        next_due_at=nxt.due_at if nxt else None,
        next_due_local=nxt.local_due_at if nxt else None,
    )


@router.delete(
    "/agents/{agent_id}/reminders/{reminder_id}",
    status_code=status.HTTP_200_OK,
    summary="Delete Reminder",
    description=(
        "Stops a reminder for good. Moments still ahead are cancelled; "
        "everything already sent stays, with its delivery log, because that "
        "history is the answer to 'did she get reminded on the 9th?' and "
        "deleting the rule is not a reason to lose it."
    ),
)
async def delete_reminder(
    agent_id: UUID,
    reminder_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(agent_id, current_user, db)
    reminder = await _require_reminder(agent_id, reminder_id, db)

    now = utcnow()
    ahead = await db.execute(
        select(Occurrence).where(
            Occurrence.reminder_id == reminder.id,
            Occurrence.due_at > now,
            Occurrence.status.in_(["scheduled", "claimed"]),
        )
    )
    cancelled = 0
    for occurrence in ahead.scalars().all():
        occurrence.status = "cancelled"
        occurrence.outcome_reason = "The reminder was deleted."
        cancelled += 1

    # The row stays so its past occurrences keep a parent to point at, and so
    # the delivery log under them survives. deleted_at hides it from every
    # list, stops the nightly top-up generating from it, and stops the tick
    # claiming anything of its own.
    reminder.deleted_at = utcnow()

    await db.commit()

    logger.info(
        "reminder_deleted",
        reminder_id=str(reminder.id),
        occurrences_cancelled=cancelled,
    )

    return {
        "deleted": True,
        "occurrences_cancelled": cancelled,
        "history_kept": True,
    }


@router.post(
    "/agents/{agent_id}/reminders/{reminder_id}/send-now",
    response_model=OccurrenceResponse,
    summary="Send This Reminder Now",
    description=(
        "The test button. Writes a one-off occurrence due immediately and runs "
        "one tick, so the message arrives in seconds rather than at the top of "
        "the next minute.\n\n"
        "This sends a real message to the real person. Quiet hours still apply."
    ),
)
async def send_now(
    agent_id: UUID,
    reminder_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    engine: ReminderEngine = Depends(_get_engine),
):
    await _require_agent(agent_id, current_user, db)
    reminder = await _require_reminder(agent_id, reminder_id, db)

    now = utcnow()
    occurrence = Occurrence(
        reminder_id=reminder.id,
        due_at=now,
        local_due_at=to_local(now, reminder.timezone),
        status="scheduled",
        # A test send is its own moment, so it carries no expiry offset and no
        # history. It is deliberately a real occurrence rather than a special
        # path: a test that does not use the engine proves nothing about it.
        offset_days=None,
    )
    db.add(occurrence)
    await db.flush()
    occurrence_id = occurrence.id
    await db.commit()

    await engine.tick(limit=50)

    refreshed = await db.execute(
        select(Occurrence).where(Occurrence.id == occurrence_id)
    )
    return refreshed.scalar_one()


# ----------------------------------------------------------------
# Agenda
# ----------------------------------------------------------------


@router.get(
    "/agents/{agent_id}/agenda",
    response_model=AgendaResponse,
    summary="Reminders Agenda",
    description=(
        "Occurrences grouped Overdue / Today / This week / Later. A plain "
        "query, because occurrences are generated ahead of time rather than "
        "computed on demand."
    ),
)
async def agenda(
    agent_id: UUID,
    days: int = Query(default=30, ge=1, le=365),
    include_closed: bool = Query(
        default=False,
        description="Include done, missed and cancelled occurrences.",
    ),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(agent_id, current_user, db)

    now = utcnow()
    horizon = now + timedelta(days=days)

    query = (
        select(Occurrence)
        .join(Reminder, Reminder.id == Occurrence.reminder_id)
        .options(joinedload(Occurrence.reminder).joinedload(Reminder.person))
        .where(
            Reminder.agent_id == agent_id,
            Reminder.deleted_at.is_(None),
            Occurrence.due_at <= horizon,
        )
        .order_by(Occurrence.due_at)
    )
    if not include_closed:
        # "missed" belongs in the default view even though it is a terminal
        # status. The agenda is what is coming AND what was missed: a reminder
        # that exhausted every rung of the ladder is the single most important
        # row on this page, and leaving it out meant the dashboard showed
        # nothing at all for the night nobody answered. Done and cancelled
        # stay behind include_closed — they are settled, and they are noise.
        query = query.where(
            Occurrence.status.in_(["scheduled", "claimed", "sent", "missed"])
        )

    rows = (await db.execute(query)).unique().scalars().all()

    buckets: dict[str, list[AgendaItem]] = {
        "overdue": [],
        "today": [],
        "this_week": [],
        "later": [],
    }

    for occurrence in rows:
        reminder = occurrence.reminder
        item = AgendaItem(
            occurrence=OccurrenceResponse.model_validate(occurrence),
            reminder_title=reminder.title,
            person_name=reminder.person.name,
            channel_ladder=list(reminder.channel_ladder or []),
        )

        # "Today" is decided in the reminder's own timezone, not the server's.
        # A reminder due 23:30 in Chennai is today for the person it is for,
        # whatever date it is in UTC.
        local_now = to_local(now, reminder.timezone)
        local_due = occurrence.local_due_at

        # A missed occurrence is overdue by definition — it is in the past and
        # nobody answered. Without it here it fell through to the date tests
        # below and surfaced under "This week", which reads as something still
        # to come.
        if occurrence.due_at < now and occurrence.status in (
            "scheduled",
            "claimed",
            "missed",
        ):
            buckets["overdue"].append(item)
        elif local_due.date() == local_now.date():
            buckets["today"].append(item)
        elif local_due.date() <= (local_now + timedelta(days=7)).date():
            buckets["this_week"].append(item)
        else:
            buckets["later"].append(item)

    return AgendaResponse(**buckets, total=len(rows))


# ----------------------------------------------------------------
# Answers — from the dashboard
# ----------------------------------------------------------------


@router.post(
    "/occurrences/{occurrence_id}/done",
    response_model=AnswerResponse,
    summary="Mark Done",
)
async def mark_done(
    occurrence_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    engine: ReminderEngine = Depends(_get_engine),
):
    await _require_occurrence(occurrence_id, current_user, db)
    changed = await engine.mark_done(occurrence_id, channel="dashboard")
    return AnswerResponse(
        occurrence_id=occurrence_id,
        status="done",
        changed=changed,
        message="Closed." if changed else "It was already closed.",
    )


@router.post(
    "/occurrences/{occurrence_id}/snooze",
    response_model=AnswerResponse,
    summary="Snooze",
    description=(
        "Pushes this one occurrence back and writes a new one at the new time. "
        "The repeat rule is untouched, so snoozing tonight does not move next "
        "month."
    ),
)
async def snooze(
    occurrence_id: UUID,
    payload: SnoozeRequest,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    engine: ReminderEngine = Depends(_get_engine),
):
    await _require_occurrence(occurrence_id, current_user, db)

    until = utcnow() + timedelta(minutes=payload.minutes)
    result = await engine.snooze(occurrence_id, until=until, channel="dashboard")

    if result is None:
        raise HTTPException(
            status_code=409,
            detail="That reminder is already closed, so it cannot be snoozed.",
        )

    return AnswerResponse(
        occurrence_id=occurrence_id,
        status="snoozed",
        changed=True,
        message=f"Put off until {result:%d %b %H:%M} UTC.",
    )


@router.get(
    "/occurrences/{occurrence_id}/deliveries",
    summary="Delivery Log",
    description=(
        "Every attempt made for this occurrence, including the channels that "
        "were skipped and why. This is what makes a 'missed' honest."
    ),
)
async def occurrence_deliveries(
    occurrence_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_occurrence(occurrence_id, current_user, db)
    rows = (
        (
            await db.execute(
                select(Delivery)
                .where(Delivery.occurrence_id == occurrence_id)
                .order_by(Delivery.created_at)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "channel": d.channel,
            "provider": d.provider,
            "status": d.status,
            "recipient": d.recipient,
            "provider_message_id": d.provider_message_id,
            "error": d.error,
            "cost": float(d.cost) if d.cost is not None else None,
            "attempt_no": int(d.attempt_no) if d.attempt_no is not None else None,
            "created_at": d.created_at,
        }
        for d in rows
    ]


# ----------------------------------------------------------------
# Answers — from a link in a message, with no login
# ----------------------------------------------------------------


def _page(title: str, line: str, ok: bool = True) -> HTMLResponse:
    """
    The page a person sees after tapping a link in a reminder.

    Deliberately one sentence and no navigation. The reader may be elderly, on
    a slow connection, on a basic phone browser, and has no account here. The
    only thing they need is confirmation that their tap registered.
    """
    accent = "#0f766e" if ok else "#b91c1c"
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin:0; min-height:100vh; display:grid; place-items:center;
         font: 16px/1.6 system-ui, -apple-system, "Segoe UI", sans-serif;
         background:#fafaf9; color:#1c1917; padding:24px; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background:#18181b; color:#f4f4f5; }}
  }}
  .card {{ max-width:26rem; text-align:center; }}
  .mark {{ font-size:2.5rem; color:{accent}; line-height:1; }}
  h1 {{ font-size:1.25rem; margin:.75rem 0 .25rem; }}
  p {{ margin:0; opacity:.75; }}
</style>
</head><body>
  <div class="card">
    <div class="mark">{"&#10003;" if ok else "&#33;"}</div>
    <h1>{title}</h1>
    <p>{line}</p>
  </div>
</body></html>""",
        status_code=200 if ok else 400,
    )


@router.get(
    "/r/{occurrence_id}/done",
    include_in_schema=False,
    response_class=HTMLResponse,
)
async def answer_done(
    occurrence_id: UUID,
    t: str = Query(default=""),
    engine: ReminderEngine = Depends(_get_engine),
):
    """Close a reminder from a link. No login — the token is the authority."""
    if not verify_token(occurrence_id, "done", t):
        logger.warning("answer_token_rejected", occurrence_id=str(occurrence_id))
        return _page(
            "That link did not work",
            "It may have been altered in transit. Please use the link in the "
            "original message.",
            ok=False,
        )

    changed = await engine.mark_done(occurrence_id, channel="email")
    return _page(
        "Thank you",
        "This reminder is closed."
        if changed
        else "This reminder was already closed.",
    )


@router.get(
    "/r/{occurrence_id}/snooze",
    include_in_schema=False,
    response_class=HTMLResponse,
)
async def answer_snooze(
    occurrence_id: UUID,
    t: str = Query(default=""),
    minutes: int = Query(default=60, ge=1, le=1440),
    engine: ReminderEngine = Depends(_get_engine),
):
    if not verify_token(occurrence_id, "snooze", t):
        logger.warning("answer_token_rejected", occurrence_id=str(occurrence_id))
        return _page(
            "That link did not work",
            "It may have been altered in transit. Please use the link in the "
            "original message.",
            ok=False,
        )

    until = utcnow() + timedelta(minutes=minutes)
    result = await engine.snooze(occurrence_id, until=until, channel="email")

    if result is None:
        return _page("Already closed", "There is nothing left to put off here.")

    return _page("Put off for now", f"We will remind you again in {minutes} minutes.")
