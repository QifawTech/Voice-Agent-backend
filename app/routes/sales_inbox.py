"""
Sales Assistant — the owner's inbox, leads and lead analytics (phase 4).

Every route is scoped to one sales agent the caller may see
(_require_sales_agent), and every row is read with that agent's id, so one
business can never read, move or reply in another's chats or leads. Ids sent
by the browser (users, offerings, saved messages, files) are checked to
belong to the same business before use.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user, require_role
from app.models.admin_user import AdminUser
from app.models.sales import (
    SalesCampaign,
    SalesContact,
    SalesConversation,
    SalesEscalation,
    SalesLead,
    SalesLeadActivity,
    SalesMessage,
    SalesNote,
    SalesOffering,
    SalesSettings,
)
from app.routes.sales import _message_view, _require_sales_agent
from app.schemas.sales import (
    ActivityView,
    AttentionChat,
    CampaignLeadStats,
    ConversationDetail,
    ConversationView,
    EscalationView,
    LeadAnalytics,
    LeadCreate,
    LeadDetail,
    LeadFieldView,
    LeadPatch,
    LeadView,
    ManualReplyIn,
    ManualReplyResult,
    NoteIn,
    NoteView,
    ReplyPermission,
    ResolveIn,
    SalesOverview,
    StageCount,
    StageIn,
    TeamMember,
)
from app.services.sales import inbox, leads, queue
from app.services.sales import scope as scope_mod
from app.services.sales.scope import DataScope
from app.services.sales.config import SalesConfig, read_config
from app.services.sales.outbound import SERVICE_WINDOW, deliver_conversation, window_open
from app.services.sales.sender import RecordingSender

router = APIRouter(prefix="/api/v1/agents/{agent_id}/sales", tags=["Sales Assistant — inbox and leads"])
logger = get_logger(__name__)


def _actor(user: AdminUser) -> leads.Actor:
    return leads.Actor("owner", user.id, user.full_name or user.email)


async def _cfg(db, agent_id) -> SalesConfig:
    row = await db.get(SalesSettings, agent_id)
    return read_config(row.config if row else None)


def _redis():
    try:
        from app.redis_client import get_redis_sync

        return get_redis_sync()
    except Exception:  # noqa: BLE001 — Redis is only the doorbell and a cache
        return None


def _esc_view(e: SalesEscalation) -> EscalationView:
    return EscalationView(
        id=e.id, conversation_id=e.conversation_id, lead_id=e.lead_id, question=e.question,
        reason_code=e.reason_code, reason=e.reason, status=e.status, times_raised=e.times_raised,
        first_raised_at=e.first_raised_at, last_raised_at=e.last_raised_at, notify_status=e.notify_status,
        resolved_at=e.resolved_at, resolved_by_name=e.resolved_by_name, resolution_note=e.resolution_note)


def _note_view(n: SalesNote) -> NoteView:
    return NoteView(id=n.id, author_name=n.author_name, body=n.body, created_at=n.created_at)


async def _campaign_names(db, agent_id) -> dict:
    return dict((await db.execute(select(SalesCampaign.id, SalesCampaign.name)
                                  .where(SalesCampaign.agent_id == agent_id))).all())


def _camp(names: dict, cid) -> dict | None:
    return {"id": str(cid), "name": names.get(cid, "(deleted campaign)")} if cid else None


async def _lead_view(db, cfg: SalesConfig, lead: SalesLead, contact: SalesContact, names: dict,
                     *, detail: bool = False):
    offerings = []
    if lead.offering_ids:
        ids = []
        for i in lead.offering_ids:
            try:
                ids.append(UUID(str(i)))
            except ValueError:
                continue
        rows = dict((await db.execute(select(SalesOffering.id, SalesOffering.name).where(
            SalesOffering.agent_id == lead.agent_id, SalesOffering.id.in_(ids)))).all())
        offerings = [{"id": str(i), "name": rows[i]} for i in ids if i in rows]
    escs = [e for e in await leads.open_escalations(db, lead.agent_id, lead.conversation_id)]
    fields = []
    for f in cfg.lead_fields:
        entry = (lead.fields or {}).get(f.key) or {}
        fields.append(LeadFieldView(
            key=f.key, label=f.label, type=f.type, role=f.role, options=f.options,
            required_to_qualify=f.required_to_qualify, value=entry.get("value"), source=entry.get("source"),
            at=entry.get("at"), by=entry.get("by"), suggestion=(lead.suggestions or {}).get(f.key)))
    # A legacy value for a field the business no longer has: still shown.
    for key, sug in (lead.suggestions or {}).items():
        if key not in {f.key for f in cfg.lead_fields}:
            fields.append(LeadFieldView(key=key, label=key, type="text", suggestion=sug))
    stage = cfg.stage(lead.stage)
    assigned = None
    if lead.assigned_user_id:
        u = await db.get(AdminUser, lead.assigned_user_id)
        if u is not None:
            assigned = {"id": str(u.id), "name": u.full_name or u.email}
    base = dict(
        id=lead.id, conversation_id=lead.conversation_id, contact_id=lead.contact_id,
        customer_name=contact.profile_name, customer_number=contact.wa_id,
        opted_out=contact.opted_out_at is not None, title=lead.title, stage=lead.stage,
        stage_label=stage.label if stage else lead.stage, stage_kind=lead.stage_kind,
        owner_only_stage=bool(stage and not stage.ai_may_set), fields=fields, offerings=offerings,
        source=lead.source, first_campaign=_camp(names, lead.first_campaign_id),
        current_campaign=_camp(names, lead.current_campaign_id),
        acquisition_source=contact.acquisition_source,
        acquisition_campaign=_camp(names, contact.acquisition_campaign_id), assigned_user=assigned,
        created_by=lead.created_by, is_returning=lead.is_returning, previous_lead_id=lead.previous_lead_id,
        last_interaction_at=lead.last_interaction_at, qualified=leads.is_qualified(cfg, lead),
        qualified_at=lead.qualified_at, won_at=lead.won_at, won_value=lead.won_value, won_note=lead.won_note,
        lost_at=lead.lost_at, lost_reason=lead.lost_reason, closed_at=lead.closed_at, created_at=lead.created_at,
        summary=leads.summary(cfg, lead, offering_names=[o["name"] for o in offerings],
                              open_questions=[e.question for e in escs]),
        open_questions=[_esc_view(e) for e in escs],
    )
    if not detail:
        return LeadView(**base)
    acts = (await db.execute(select(SalesLeadActivity).where(
        SalesLeadActivity.agent_id == lead.agent_id, SalesLeadActivity.lead_id == lead.id)
        .order_by(SalesLeadActivity.at.desc()).limit(200))).scalars().all()
    notes = (await db.execute(select(SalesNote).where(
        SalesNote.agent_id == lead.agent_id, SalesNote.conversation_id == lead.conversation_id)
        .order_by(SalesNote.created_at.desc()))).scalars().all()
    return LeadDetail(**base, activities=[ActivityView(id=a.id, at=a.at, actor=a.actor, actor_name=a.actor_name,
                                                       kind=a.kind, data=a.data or {}) for a in acts],
                      notes=[_note_view(n) for n in notes])


async def _lead(db, agent_id, lead_id) -> SalesLead:
    lead = (await db.execute(select(SalesLead).where(SalesLead.id == lead_id, SalesLead.agent_id == agent_id)
                             .with_for_update())).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    return lead


def _inbox_http(exc: inbox.InboxError) -> HTTPException:
    status = 404 if exc.code == "not_found" else 409 if exc.code in (
        "window_closed", "not_connected", "opted_out", "not_taken_over") else 422
    return HTTPException(status_code=status, detail={"code": exc.code, "message": str(exc)})


# ---------------------------------------------------------------- the inbox list


@router.get("/inbox", response_model=list[ConversationView])
async def inbox_list(
    agent_id: UUID,
    q: str | None = None,
    show: str = "all",  # all | unread | attention | taken_over | opted_out | test
    stage: str | None = None,
    campaign_id: UUID | None = None,
    limit: int = 100,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    now = datetime.now(timezone.utc)
    stmt = (select(SalesConversation, SalesContact, SalesLead)
            .join(SalesContact, SalesContact.id == SalesConversation.contact_id)
            .outerjoin(SalesLead, (SalesLead.id == SalesConversation.lead_id) & (SalesLead.agent_id == agent.id))
            .where(SalesConversation.agent_id == agent.id, SalesContact.agent_id == agent.id))
    if q and q.strip():
        like = f"%{q.strip()[:100]}%"
        in_text = select(SalesMessage.conversation_id).where(SalesMessage.agent_id == agent.id,
                                                             SalesMessage.body.ilike(like))
        stmt = stmt.where(or_(SalesContact.profile_name.ilike(like), SalesContact.wa_id.ilike(like),
                              SalesLead.title.ilike(like), SalesConversation.id.in_(in_text)))
    if show == "unread":
        stmt = stmt.where(SalesConversation.unread_count > 0)
    elif show == "attention":
        stmt = stmt.where(SalesConversation.needs_attention.is_(True))
    elif show == "taken_over":
        stmt = stmt.where(SalesConversation.mode == "human")
    elif show == "opted_out":
        stmt = stmt.where(SalesContact.opted_out_at.is_not(None))
    elif show == "test":
        stmt = stmt.where(SalesConversation.is_simulated.is_(True))
    if stage:
        stmt = stmt.where(SalesLead.stage == stage)
    if campaign_id:
        stmt = stmt.where(or_(SalesConversation.campaign_id == campaign_id,
                              SalesLead.first_campaign_id == campaign_id))
    rows = (await db.execute(stmt.order_by(SalesConversation.updated_at.desc())
                             .limit(max(1, min(limit, 300))))).all()
    ids = [c.id for c, _, _ in rows]
    open_counts = dict((await db.execute(
        select(SalesEscalation.conversation_id, func.count()).where(
            SalesEscalation.agent_id == agent.id, SalesEscalation.status == "open",
            SalesEscalation.conversation_id.in_(ids)).group_by(SalesEscalation.conversation_id))).all()) if ids else {}
    last = {}
    if ids:
        sub = (select(SalesMessage.conversation_id, func.max(SalesMessage.created_at).label("at"))
               .where(SalesMessage.agent_id == agent.id, SalesMessage.conversation_id.in_(ids))
               .group_by(SalesMessage.conversation_id).subquery())
        for m in (await db.execute(select(SalesMessage).join(
                sub, (sub.c.conversation_id == SalesMessage.conversation_id) & (sub.c.at == SalesMessage.created_at))
                .where(SalesMessage.agent_id == agent.id))).scalars().all():
            last[m.conversation_id] = m
    names = await _campaign_names(db, agent.id)
    out = []
    for c, p, lead in rows:
        st = cfg.stage(lead.stage) if lead else None
        m = last.get(c.id)
        preview = None
        if m is not None:
            preview = m.body or f"[{m.kind}]"
            if m.direction == "out":
                preview = ("You: " if m.sender == "human" else "Assistant: ") + preview
        out.append(ConversationView(
            id=c.id, contact_id=p.id, customer_number=p.wa_id, customer_name=p.profile_name, mode=c.mode,
            is_simulated=c.is_simulated, opted_out=p.opted_out_at is not None, needs_attention=c.needs_attention,
            attention_reason=c.attention_reason, unread_count=c.unread_count, last_inbound_at=c.last_inbound_at,
            last_outbound_at=c.last_outbound_at, window_open=window_open(c.last_inbound_at, now),
            updated_at=c.updated_at, campaign_id=c.campaign_id, campaign_name=names.get(c.campaign_id),
            acquisition_source=p.acquisition_source, acquisition_campaign_id=p.acquisition_campaign_id,
            lead_id=lead.id if lead else None, lead_stage=lead.stage if lead else None,
            lead_stage_label=(st.label if st else lead.stage) if lead else None,
            lead_stage_kind=lead.stage_kind if lead else None, open_questions=open_counts.get(c.id, 0),
            taken_over_at=c.taken_over_at, last_message=(preview or "")[:140] or None,
            last_message_at=m.created_at if m else None,
        ))
    return out


async def _conversation(db, agent_id, conversation_id) -> SalesConversation:
    c = (await db.execute(select(SalesConversation).where(
        SalesConversation.id == conversation_id, SalesConversation.agent_id == agent_id))).scalar_one_or_none()
    if c is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return c


@router.get("/inbox/{conversation_id}", response_model=ConversationDetail)
async def inbox_detail(agent_id: UUID, conversation_id: UUID, current_user: AdminUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    c = await _conversation(db, agent.id, conversation_id)
    return await _detail(db, agent, c)


async def _detail(db, agent, c: SalesConversation) -> ConversationDetail:
    cfg = await _cfg(db, agent.id)
    contact = await db.get(SalesContact, c.contact_id)
    now = datetime.now(timezone.utc)
    names = await _campaign_names(db, agent.id)
    lead_row = await db.get(SalesLead, c.lead_id) if c.lead_id else None
    lead = await _lead_view(db, cfg, lead_row, contact, names) if lead_row else None
    escs = (await db.execute(select(SalesEscalation).where(
        SalesEscalation.agent_id == agent.id, SalesEscalation.conversation_id == c.id)
        .order_by(SalesEscalation.status, SalesEscalation.last_raised_at.desc()).limit(100))).scalars().all()
    notes = (await db.execute(select(SalesNote).where(SalesNote.agent_id == agent.id, SalesNote.conversation_id == c.id)
                              .order_by(SalesNote.created_at.desc()))).scalars().all()
    ok, code, why = inbox.can_reply(c, contact, agent, now)
    taken_name = None
    if c.mode == "human":
        if c.taken_over_by:
            u = await db.get(AdminUser, c.taken_over_by)
            taken_name = (u.full_name or u.email) if u else None
        else:
            taken_name = "Paused automatically (Settings)"
    others = (await db.execute(select(SalesLead).where(
        SalesLead.agent_id == agent.id, SalesLead.contact_id == contact.id,
        SalesLead.id != (c.lead_id or contact.id)).order_by(SalesLead.created_at.desc()).limit(20))).scalars().all()
    other_leads = [{"id": str(o.id), "title": o.title, "stage": o.stage,
                    "stage_label": (cfg.stage(o.stage).label if cfg.stage(o.stage) else o.stage),
                    "stage_kind": o.stage_kind, "closed": o.closed_at is not None,
                    "created_at": o.created_at.isoformat()} for o in others]
    view = (await inbox_list_one(db, agent, cfg, c, contact, lead_row, names, now))
    return ConversationDetail(
        conversation=view, lead=lead, escalations=[_esc_view(e) for e in escs],
        notes=[_note_view(n) for n in notes],
        reply=ReplyPermission(allowed=ok, code=code, reason=why, opted_out=contact.opted_out_at is not None,
                              window_closes_at=(c.last_inbound_at + SERVICE_WINDOW) if c.last_inbound_at else None),
        taken_over_by_name=taken_name, other_leads=other_leads)


async def inbox_list_one(db, agent, cfg, c, p, lead, names, now) -> ConversationView:
    st = cfg.stage(lead.stage) if lead else None
    n_open = (await db.execute(select(func.count()).select_from(SalesEscalation).where(
        SalesEscalation.agent_id == agent.id, SalesEscalation.conversation_id == c.id,
        SalesEscalation.status == "open"))).scalar_one()
    return ConversationView(
        id=c.id, contact_id=p.id, customer_number=p.wa_id, customer_name=p.profile_name, mode=c.mode,
        is_simulated=c.is_simulated, opted_out=p.opted_out_at is not None, needs_attention=c.needs_attention,
        attention_reason=c.attention_reason, unread_count=c.unread_count, last_inbound_at=c.last_inbound_at,
        last_outbound_at=c.last_outbound_at, window_open=window_open(c.last_inbound_at, now), updated_at=c.updated_at,
        campaign_id=c.campaign_id, campaign_name=names.get(c.campaign_id), acquisition_source=p.acquisition_source,
        acquisition_campaign_id=p.acquisition_campaign_id, lead_id=lead.id if lead else None,
        lead_stage=lead.stage if lead else None, lead_stage_label=(st.label if st else lead.stage) if lead else None,
        lead_stage_kind=lead.stage_kind if lead else None, open_questions=n_open, taken_over_at=c.taken_over_at)


@router.post("/inbox/{conversation_id}/read", response_model=ConversationDetail)
async def inbox_read(agent_id: UUID, conversation_id: UUID, current_user: AdminUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    try:
        c, _ = await inbox.lock_chat(db, agent.id, conversation_id)
    except inbox.InboxError as exc:
        raise _inbox_http(exc) from None
    inbox.mark_read(c)
    await db.commit()
    return await _detail(db, agent, c)


@router.post("/inbox/{conversation_id}/takeover", response_model=ConversationDetail)
async def inbox_takeover(agent_id: UUID, conversation_id: UUID, current_user: AdminUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    try:
        c, _ = await inbox.lock_chat(db, agent.id, conversation_id)
    except inbox.InboxError as exc:
        raise _inbox_http(exc) from None
    await inbox.take_over(db, c, _actor(current_user), datetime.now(timezone.utc), redis=_redis())
    await db.commit()
    return await _detail(db, agent, c)


@router.post("/inbox/{conversation_id}/resume", response_model=ConversationDetail)
async def inbox_resume(agent_id: UUID, conversation_id: UUID, current_user: AdminUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    try:
        c, _ = await inbox.lock_chat(db, agent.id, conversation_id)
        await inbox.resume(db, c, _actor(current_user), datetime.now(timezone.utc))
    except inbox.InboxError as exc:
        raise _inbox_http(exc) from None
    await db.commit()
    return await _detail(db, agent, c)


@router.post("/inbox/{conversation_id}/messages", response_model=ManualReplyResult)
async def inbox_reply(agent_id: UUID, conversation_id: UUID, body: ManualReplyIn,
                      current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    now = datetime.now(timezone.utc)
    redis = _redis()
    try:
        c, contact = await inbox.lock_chat(db, agent.id, conversation_id)
        message_id, took_over = await inbox.send_manual(
            db, c, contact, agent, actor=_actor(current_user), kind=body.kind, text=body.text,
            media_id=body.media_id, saved_message_id=body.saved_message_id, client_id=body.client_id,
            now=now, redis=redis)
    except inbox.InboxError as exc:
        await db.rollback()
        raise _inbox_http(exc) from None
    simulated = c.is_simulated or contact.is_simulated or contact.wa_id.startswith("sim-")
    await db.commit()
    if simulated:
        # Test chat: "sent" at once by the recorder. It cannot reach WhatsApp.
        from app.database import async_session_factory

        await deliver_conversation(async_session_factory, c.id, sender=RecordingSender(), now=now)
        note = "Test chat: recorded, not sent to WhatsApp."
    else:
        # The sales worker sends it, from this business's own number, with
        # the same once-only rules as every other reply.
        await queue.push(redis, c.id)
        note = "Queued. It is sent from your WhatsApp number within a few seconds."
    if took_over:
        note += " The assistant is paused for this chat until you resume it."
    m = (await db.execute(select(SalesMessage).where(SalesMessage.id == message_id,
                                                     SalesMessage.agent_id == agent_id)
                          .execution_options(populate_existing=True))).scalar_one()
    return ManualReplyResult(message=_message_view(m), took_over=took_over, note=note)


@router.post("/inbox/{conversation_id}/notes", response_model=NoteView)
async def inbox_note(agent_id: UUID, conversation_id: UUID, body: NoteIn,
                     current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    try:
        c, _ = await inbox.lock_chat(db, agent.id, conversation_id)
        note = await inbox.add_note(db, c, _actor(current_user), body.body, datetime.now(timezone.utc))
    except inbox.InboxError as exc:
        raise _inbox_http(exc) from None
    await db.commit()
    return _note_view(note)


@router.post("/escalations/{escalation_id}/resolve", response_model=EscalationView)
async def resolve_escalation(agent_id: UUID, escalation_id: UUID, body: ResolveIn,
                             current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    esc = (await db.execute(select(SalesEscalation).where(
        SalesEscalation.id == escalation_id, SalesEscalation.agent_id == agent.id))).scalar_one_or_none()
    if esc is None:
        raise HTTPException(status_code=404, detail="Question not found")
    try:
        c, _ = await inbox.lock_chat(db, agent.id, esc.conversation_id)
        await leads.resolve(db, esc, c, actor=_actor(current_user), note=body.note, now=datetime.now(timezone.utc))
    except (inbox.InboxError, leads.LeadError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    await db.commit()
    return _esc_view(esc)


# ---------------------------------------------------------------- leads


@router.get("/team", response_model=list[TeamMember])
async def team(agent_id: UUID, current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """People a lead can be assigned to: this business's own account users."""
    agent = await _require_sales_agent(agent_id, current_user, db)
    rows = (await db.execute(select(AdminUser).where(AdminUser.account_id == agent.account_id,
                                                     AdminUser.is_active.is_(True))
                             .order_by(AdminUser.full_name))).scalars().all()
    return [TeamMember(id=u.id, name=u.full_name or u.email, email=u.email) for u in rows]


def _lead_query(agent_id, user, *, q, stage, kind, campaign_id, assigned, data):
    """The leads list and the CSV export share one filter, so they always agree."""
    stmt = (select(SalesLead, SalesContact).join(SalesContact, SalesContact.id == SalesLead.contact_id)
            .where(SalesLead.agent_id == agent_id, SalesContact.agent_id == agent_id))
    if data in ("real", "test"):
        stmt = stmt.where(SalesLead.contact_id.in_(scope_mod.contacts(agent_id, data)))
    if q and q.strip():
        like = f"%{q.strip()[:100]}%"
        stmt = stmt.where(or_(SalesContact.profile_name.ilike(like), SalesContact.wa_id.ilike(like),
                              SalesLead.title.ilike(like)))
    if stage:
        stmt = stmt.where(SalesLead.stage == stage)
    if kind in ("open", "won", "lost"):
        stmt = stmt.where(SalesLead.stage_kind == kind)
    if campaign_id:
        stmt = stmt.where(or_(SalesLead.first_campaign_id == campaign_id, SalesLead.current_campaign_id == campaign_id))
    if assigned == "me":
        stmt = stmt.where(SalesLead.assigned_user_id == user.id)
    elif assigned == "nobody":
        stmt = stmt.where(SalesLead.assigned_user_id.is_(None))
    return stmt.order_by(SalesLead.last_interaction_at.desc().nullslast(), SalesLead.created_at.desc())


@router.get("/leads", response_model=list[LeadView])
async def list_leads(agent_id: UUID, q: str | None = None, stage: str | None = None, kind: str | None = None,
                     campaign_id: UUID | None = None, assigned: str | None = None, data: str = "all",
                     limit: int = 200,
                     current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    stmt = _lead_query(agent.id, current_user, q=q, stage=stage, kind=kind, campaign_id=campaign_id,
                       assigned=assigned, data=data)
    rows = (await db.execute(stmt.limit(max(1, min(limit, 500))))).all()
    names = await _campaign_names(db, agent.id)
    return [await _lead_view(db, cfg, lead, contact, names) for lead, contact in rows]


# A cell that starts with one of these is run as a formula by Excel, Sheets and
# LibreOffice. A customer could type "=HYPERLINK(...)" as their name.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r", "\uff1d", "\uff0b", "\uff0d", "\uff20")
_SOURCE_LABEL = {"ai": "AI reading (not confirmed)", "customer": "Customer said", "owner": "Confirmed by a person"}
EXPORT_MAX_ROWS = 10000


def csv_cell(value) -> str:
    """One CSV cell, made safe to open in a spreadsheet."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if isinstance(value, (list, tuple)):
        value = "; ".join(str(v) for v in value)
    text = str(value).replace("\x00", "")
    if text.startswith(_FORMULA_START):
        text = "'" + text
    return text


@router.get("/leads/export.csv")
async def export_leads(agent_id: UUID, q: str | None = None, stage: str | None = None, kind: str | None = None,
                       campaign_id: UUID | None = None, assigned: str | None = None, data: str = "real",
                       current_user: AdminUser = Depends(require_role("super_admin", "tenant_admin")),
                       db: AsyncSession = Depends(get_db)):
    """Download leads as a spreadsheet.

    Only this business's leads (the same check as every route here), only the
    roles that manage it, and real customers unless Test chat is asked for.
    Each detail comes with its source, so an AI reading is never mistaken for
    something the customer confirmed. Internal notes are not exported.
    """
    import csv
    import io

    if data not in ("real", "test"):
        raise HTTPException(status_code=422, detail="Export real customers or Test chat, not both together.")
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    stmt = _lead_query(agent.id, current_user, q=q, stage=stage, kind=kind, campaign_id=campaign_id,
                       assigned=assigned, data=data)
    rows = (await db.execute(stmt.limit(EXPORT_MAX_ROWS + 1))).all()
    if len(rows) > EXPORT_MAX_ROWS:
        raise HTTPException(status_code=422, detail=f"More than {EXPORT_MAX_ROWS} leads match. Narrow the filter.")
    names = await _campaign_names(db, agent.id)
    labels = {s.key: s.label for s in cfg.pipeline_stages}
    users = {}
    head = ["Lead ID", "Customer name", "WhatsApp number", "Title", "Stage", "Stage kind", "Opened", "Last message",
            "Returning customer", "Qualified", "Won on", "Amount recorded when won", "Lost reason",
            "Looked after by", "Campaign that brought this lead", "Opted out of promotions", "Test chat"]
    for f in cfg.lead_fields:
        head += [f.label, f"{f.label} (source)"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow([csv_cell(h) for h in head])
    has_required = any(f.required_to_qualify for f in cfg.lead_fields)
    for lead, contact in rows:
        if lead.assigned_user_id and lead.assigned_user_id not in users:
            u = await db.get(AdminUser, lead.assigned_user_id)
            users[lead.assigned_user_id] = (u.full_name or u.email) if u else ""
        details = lead.fields or {}
        row = [lead.id, contact.profile_name, contact.wa_id, lead.title, labels.get(lead.stage, lead.stage),
               lead.stage_kind, lead.created_at, lead.last_interaction_at, lead.is_returning,
               (lead.qualified_at is not None) if has_required else None, lead.won_at, lead.won_value,
               lead.lost_reason or None, users.get(lead.assigned_user_id) if lead.assigned_user_id else None,
               names.get(lead.first_campaign_id) if lead.first_campaign_id else None,
               bool(getattr(contact, "opted_out_at", None)), scope_mod.is_test_contact(contact)]
        for f in cfg.lead_fields:
            d = details.get(f.key) or {}
            row += [d.get("value"), _SOURCE_LABEL.get(d.get("source")) if d.get("value") is not None else None]
        w.writerow([csv_cell(v) for v in row])
    logger.info("sales_leads_exported", agent_id=str(agent.id), user_id=str(current_user.id), rows=len(rows),
                data=data)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="leads-{data}-{stamp}.csv"',
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/leads/{lead_id}", response_model=LeadDetail)
async def get_lead(agent_id: UUID, lead_id: UUID, current_user: AdminUser = Depends(get_current_user),
                   db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    lead = (await db.execute(select(SalesLead).where(SalesLead.id == lead_id, SalesLead.agent_id == agent.id))
            ).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    return await _lead_view(db, await _cfg(db, agent.id), lead, await db.get(SalesContact, lead.contact_id),
                            await _campaign_names(db, agent.id), detail=True)


async def _owned_offerings(db, agent_id, ids: list[UUID]) -> list[str]:
    if not ids:
        return []
    found = set((await db.execute(select(SalesOffering.id).where(SalesOffering.agent_id == agent_id,
                                                                 SalesOffering.id.in_(ids)))).scalars().all())
    missing = [str(i) for i in ids if i not in found]
    if missing:
        raise HTTPException(status_code=422, detail="Not this business's items: " + ", ".join(missing))
    return [str(i) for i in dict.fromkeys(ids)]


@router.post("/leads", response_model=LeadDetail, status_code=201)
async def create_lead(agent_id: UUID, body: LeadCreate, current_user: AdminUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    """A second opportunity with the same customer, opened by a person. The chat's details go into it from now on."""
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    now = datetime.now(timezone.utc)
    try:
        c, contact = await inbox.lock_chat(db, agent.id, body.conversation_id)
    except inbox.InboxError as exc:
        raise _inbox_http(exc) from None
    offering_ids = await _owned_offerings(db, agent.id, body.offering_ids)
    first = cfg.first_stage()
    lead = SalesLead(agent_id=agent.id, contact_id=contact.id, conversation_id=c.id, title=body.title.strip(),
                     stage=first, stage_kind="open", stage_changed_at=now, fields={}, suggestions={},
                     offering_ids=offering_ids, source="campaign" if c.campaign_id else "direct",
                     first_campaign_id=c.campaign_id, current_campaign_id=c.campaign_id, created_by="owner",
                     is_returning=True, last_interaction_at=now, created_at=now, updated_at=now,
                     won_note="", lost_reason="")
    db.add(lead)
    await db.flush()
    leads.activity(db, lead, "created", _actor(current_user), now, {"stage": first, "by_hand": True,
                                                                    "previous_active_lead": str(c.lead_id) if c.lead_id else None})
    c.lead_id = lead.id
    await db.commit()
    return await _lead_view(db, cfg, lead, contact, await _campaign_names(db, agent.id), detail=True)


@router.patch("/leads/{lead_id}", response_model=LeadDetail)
async def update_lead(agent_id: UUID, lead_id: UUID, body: LeadPatch, current_user: AdminUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    now = datetime.now(timezone.utc)
    lead = await _lead(db, agent.id, lead_id)
    actor = _actor(current_user)
    defs = {f.key: f for f in cfg.lead_fields}
    if body.title is not None and body.title.strip() != lead.title:
        leads.activity(db, lead, "title", actor, now, {"from": lead.title, "to": body.title.strip()})
        lead.title = body.title.strip()
    if body.unassign or body.assigned_user_id is not None:
        new = None
        if not body.unassign:
            u = await db.get(AdminUser, body.assigned_user_id)
            if u is None or u.account_id != agent.account_id or not u.is_active:
                raise HTTPException(status_code=422, detail="That person is not on this business's team.")
            new = u.id
        if new != lead.assigned_user_id:
            leads.activity(db, lead, "assigned", actor, now, {"from": str(lead.assigned_user_id) if lead.assigned_user_id
                                                              else None, "to": str(new) if new else None})
            lead.assigned_user_id = new
    values, errors = {}, {}
    for key, value in body.fields.items():
        d = defs.get(key)
        if d is None:
            errors[key] = "not one of this business's lead fields"
            continue
        if value is None or value == "":
            if key in (lead.fields or {}):
                old = (lead.fields or {})[key].get("value")
                lead.fields = {k: v for k, v in lead.fields.items() if k != key}
                leads.activity(db, lead, "detail", actor, now, {"field": key, "old": old, "new": None, "source": "owner"})
            continue
        try:
            values[key] = leads.coerce_value(d, value)
        except ValueError as exc:
            errors[key] = str(exc)
    for key in body.accept_suggestions:
        sug = (lead.suggestions or {}).get(key)
        if sug is None or key not in defs:
            errors[key] = "no suggestion to accept"
            continue
        try:
            values[key] = leads.coerce_value(defs[key], sug.get("value"))
        except ValueError as exc:
            errors[key] = f"the suggestion does not fit the field: {exc}"
    for key in body.confirm:
        cur = (lead.fields or {}).get(key)
        if cur is None or key not in defs:
            errors[key] = "nothing to confirm"
        elif key not in values:
            values[key] = cur.get("value")
    if errors:
        raise HTTPException(status_code=422, detail={"fields": errors})
    if values:
        leads.apply_details(db, lead, cfg, values, source="owner", actor=actor, now=now)
    if body.dismiss_suggestions:
        dropped = [k for k in body.dismiss_suggestions if k in (lead.suggestions or {})]
        lead.suggestions = {k: v for k, v in (lead.suggestions or {}).items() if k not in dropped}
        if dropped:
            leads.activity(db, lead, "suggestion", actor, now, {"dismissed": dropped})
    if body.offering_ids is not None:
        ids = await _owned_offerings(db, agent.id, body.offering_ids)
        if ids != (lead.offering_ids or []):
            leads.activity(db, lead, "interest", actor, now, {"set_to": ids})
            lead.offering_ids = ids
    lead.updated_at = now
    await db.commit()
    return await _lead_view(db, cfg, lead, await db.get(SalesContact, lead.contact_id),
                            await _campaign_names(db, agent.id), detail=True)


@router.post("/leads/{lead_id}/stage", response_model=LeadDetail)
async def move_lead(agent_id: UUID, lead_id: UUID, body: StageIn, current_user: AdminUser = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    lead = await _lead(db, agent.id, lead_id)
    target = cfg.stage(body.stage)
    if (target is not None and target.kind == "open" and lead.closed_at is not None
            and lead.created_by in ("auto", "backfill")):
        other = (await db.execute(select(SalesLead.id).where(
            SalesLead.agent_id == agent.id, SalesLead.contact_id == lead.contact_id, SalesLead.closed_at.is_(None),
            SalesLead.created_by.in_(("auto", "backfill")), SalesLead.id != lead.id))).first()
        if other is not None:
            raise HTTPException(status_code=409, detail="This customer already has an open lead. Close that one "
                                                        "first, or open a separate lead from the chat.")
    try:
        leads.move_stage(db, lead, cfg, body.stage, actor=_actor(current_user), now=datetime.now(timezone.utc),
                         note=body.note, won_value=body.won_value)
    except leads.LeadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if lead.stage_kind in ("won", "lost"):
        # Phase 5: a won or lost lead gets no more follow-ups.
        from app.services.sales import automation

        await automation.cancel_followups(db, code=f"lead_{lead.stage_kind}", now=datetime.now(timezone.utc),
                                          lead_id=lead.id)
    await db.commit()
    return await _lead_view(db, cfg, lead, await db.get(SalesContact, lead.contact_id),
                            await _campaign_names(db, agent.id), detail=True)


# ---------------------------------------------------------------- analytics

LEAD_DEFINITIONS = {
    "total_leads": "Leads opened in the period: a customer's first message opens one, and so does a returning "
                   "customer's first message after their previous lead was closed. Many messages are still one lead.",
    "new_leads": "Of those, customers with no earlier lead at this business.",
    "returning_leads": "Of those, customers whose earlier lead was already won or lost.",
    "qualified_leads": "Of those, leads where every detail marked 'required to qualify' has a value. Empty when "
                       "the business has marked no detail as required.",
    "needs_attention": "Of those, leads whose chat has a question waiting for a person right now.",
    "open_leads": "Of those, leads not yet marked won or lost.",
    "won": "Of those, leads a person has marked as won (a stage of kind 'won'). The assistant never marks a sale.",
    "lost": "Of those, leads a person has marked as lost.",
    "conversion_rate": "Won divided by total leads, for leads opened in the period. Open leads count in the total, "
                       "so the rate can still rise as they close.",
    "won_value_recorded": "The sum of the amounts people typed when marking leads won. Only for the leads that have "
                          "one (won_with_value). It is not revenue: a sale without an amount adds nothing.",
    "by_campaign": "Leads grouped by the campaign that brought THIS lead (the visit's campaign when it opened). "
                   "'No campaign' is everything else.",
}
LEAD_NOTE = ("A lead is an opportunity, not a sale. Customer interest, appointment requests and qualified "
             "leads are not conversions; only a lead a person marks as won is. No advertising spend, return "
             "on investment or revenue is calculated: none of that data is available here.")


async def compute_lead_analytics(db, agent_id, cfg: SalesConfig, since: datetime, until: datetime,
                                 scope: DataScope = "real") -> LeadAnalytics:
    # Real customers and Test chat are counted apart, never together, the same
    # way as campaign analytics (scope.py).
    rows = (await db.execute(select(SalesLead).where(
        SalesLead.agent_id == agent_id, SalesLead.contact_id.in_(scope_mod.contacts(agent_id, scope)),
        SalesLead.created_at >= since, SalesLead.created_at < until))).scalars().all()
    open_conv = set((await db.execute(select(SalesEscalation.conversation_id).where(
        SalesEscalation.agent_id == agent_id, SalesEscalation.status == "open"))).scalars().all())
    has_required = any(f.required_to_qualify for f in cfg.lead_fields)
    total = len(rows)
    won = [r for r in rows if r.stage_kind == "won"]
    lost = [r for r in rows if r.stage_kind == "lost"]
    values = [r.won_value for r in won if r.won_value is not None]
    order = {s.key: n for n, s in enumerate(cfg.pipeline_stages)}
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.stage] = counts.get(r.stage, 0) + 1
    by_stage = [StageCount(stage=s.key, label=s.label, kind=s.kind, leads=counts.get(s.key, 0))
                for s in cfg.pipeline_stages]
    by_stage += [StageCount(stage=k, label=f"{k} (no longer a stage)", kind="open", leads=v)
                 for k, v in counts.items() if k not in order]
    names = await _campaign_names(db, agent_id)
    groups: dict = {}
    for r in rows:
        groups.setdefault(r.first_campaign_id, []).append(r)
    by_campaign = []
    for cid, rs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        w = sum(1 for r in rs if r.stage_kind == "won")
        by_campaign.append(CampaignLeadStats(
            campaign_id=cid, name=names.get(cid, "(deleted campaign)") if cid else "No campaign",
            leads=len(rs), qualified=sum(1 for r in rs if r.qualified_at), won=w,
            lost=sum(1 for r in rs if r.stage_kind == "lost"), conversion_rate=round(w / len(rs), 4) if rs else None))
    return LeadAnalytics(
        since=since, until=until, total_leads=total, new_leads=sum(1 for r in rows if not r.is_returning),
        returning_leads=sum(1 for r in rows if r.is_returning),
        qualified_leads=sum(1 for r in rows if r.qualified_at) if has_required else None,
        needs_attention=sum(1 for r in rows if r.conversation_id in open_conv and r.closed_at is None),
        open_leads=sum(1 for r in rows if r.closed_at is None), won=len(won), lost=len(lost),
        won_value_recorded=sum(values) if values else None, won_with_value=len(values),
        conversion_rate=round(len(won) / total, 4) if total else None, by_stage=by_stage, by_campaign=by_campaign,
        definitions=LEAD_DEFINITIONS, note=LEAD_NOTE, data=scope, data_note=scope_mod.SCOPE_NOTE[scope])


@router.get("/lead-analytics", response_model=LeadAnalytics)
async def lead_analytics(agent_id: UUID, since: datetime | None = None, until: datetime | None = None,
                         data: DataScope = "real", current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    now = datetime.now(timezone.utc)
    until = until or now
    since = since or until - timedelta(days=30)
    if since.tzinfo is None or until.tzinfo is None:
        raise HTTPException(status_code=422, detail="Give dates with a time zone.")
    return await compute_lead_analytics(db, agent.id, await _cfg(db, agent.id), since, until, data)


OVERVIEW_DEFINITIONS = {
    "attention": "Chats with a question waiting for a person, or taken over by a person, right now. Oldest first.",
    "open_leads_now": "Leads not yet won or lost, whenever they were opened (the pipeline as it stands today).",
    "leads": "The Leads page numbers for the period: leads opened in it, and what has happened to them.",
    "campaigns": "The Campaigns page numbers for the period. Enquiries are not sales.",
}


@router.get("/overview", response_model=SalesOverview)
async def overview(agent_id: UUID, since: datetime | None = None, until: datetime | None = None,
                   data: DataScope = "real", current_user: AdminUser = Depends(get_current_user),
                   db: AsyncSession = Depends(get_db)):
    """One page for the owner: what came in, where leads stand, who is waiting.

    Every number is the same calculation as its own page (Leads, Campaigns), so
    the Overview can never disagree with them.
    """
    from app.routes.sales_campaigns import compute_analytics

    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    now = datetime.now(timezone.utc)
    until = until or now
    since = since or until - timedelta(days=30)
    if since.tzinfo is None or until.tzinfo is None:
        raise HTTPException(status_code=422, detail="Give dates with a time zone.")
    lead_stats = await compute_lead_analytics(db, agent.id, cfg, since, until, data)
    camps, direct = await compute_analytics(db, agent.id, since=since, until=until, scope=data)
    chats = scope_mod.conversations(agent.id, data)

    # Pipeline right now (not limited to the period).
    labels = {s.key: s for s in cfg.pipeline_stages}
    open_rows = dict((await db.execute(
        select(SalesLead.stage, func.count()).where(
            SalesLead.agent_id == agent.id, SalesLead.closed_at.is_(None),
            SalesLead.contact_id.in_(scope_mod.contacts(agent.id, data)))
        .group_by(SalesLead.stage))).all())
    by_stage = [StageCount(stage=s.key, label=s.label, kind=s.kind, leads=open_rows.get(s.key, 0))
                for s in cfg.pipeline_stages if s.kind == "open"]
    by_stage += [StageCount(stage=k, label=f"{k} (no longer a stage)", kind="open", leads=v)
                 for k, v in open_rows.items() if k not in labels]

    E = SalesEscalation
    waiting = {r[0]: (r[1], r[2]) for r in (await db.execute(
        select(E.conversation_id, func.count(), func.min(E.first_raised_at))
        .where(E.agent_id == agent.id, E.status == "open", E.conversation_id.in_(chats))
        .group_by(E.conversation_id))).all()}
    taken = set((await db.execute(select(SalesConversation.id).where(
        SalesConversation.agent_id == agent.id, SalesConversation.mode == "human",
        SalesConversation.id.in_(chats)))).scalars().all())
    ids = set(waiting) | taken
    attention = []
    if ids:
        rows = (await db.execute(
            select(SalesConversation, SalesContact).join(SalesContact, SalesContact.id == SalesConversation.contact_id)
            .where(SalesConversation.id.in_(ids), SalesConversation.agent_id == agent.id))).all()
        for conv, contact in rows:
            n, oldest_at = waiting.get(conv.id, (0, None))
            oldest_q = None
            if n:
                oldest_q = (await db.execute(select(E.question).where(
                    E.conversation_id == conv.id, E.status == "open").order_by(E.first_raised_at).limit(1))
                ).scalar_one_or_none()
            lead = await db.get(SalesLead, conv.lead_id) if conv.lead_id else None
            attention.append(AttentionChat(
                conversation_id=conv.id, customer_name=contact.profile_name, customer_number=contact.wa_id,
                waiting_questions=n, oldest_question=oldest_q, waiting_since=oldest_at or conv.taken_over_at,
                taken_over=conv.mode == "human",
                lead_stage_label=(labels[lead.stage].label if lead and lead.stage in labels else
                                  (lead.stage if lead else None))))
    far = datetime.max.replace(tzinfo=timezone.utc)
    attention.sort(key=lambda a: a.waiting_since or far)
    from app.routes.sales_automation import automation_metrics

    auto = await automation_metrics(db, agent.id, since, until, data)
    definitions = {**OVERVIEW_DEFINITIONS, **auto.pop("definitions")}
    return SalesOverview(
        data=data, data_note=scope_mod.SCOPE_NOTE[data], since=since, until=until, leads=lead_stats,
        campaigns=camps, not_from_campaigns=direct, attention=attention[:20], attention_total=len(attention),
        open_leads_now=sum(open_rows.values()), open_leads_by_stage=by_stage, definitions=definitions,
        followups=auto["followups"], broadcasts=auto["broadcasts"])
