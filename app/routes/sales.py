"""
Voice Agent Platform — Sales Assistant routes (phase 1)

    GET  /api/v1/sales/presets                                   starter packs
    GET  /api/v1/agents/{id}/sales/settings                      what is configured
    PUT  /api/v1/agents/{id}/sales/settings                      save it (checked)
    POST /api/v1/agents/{id}/sales/settings/apply-preset         start from a pack
    GET  /api/v1/agents/{id}/sales/conversations                 chats, newest first
    GET  /api/v1/agents/{id}/sales/conversations/{cid}/messages  one chat
    POST /api/v1/agents/{id}/sales/simulate                      a pretend customer

Every route goes through _require_agent (404 for another account's agent) and
then checks the agent is a sales agent. Every query is filtered by agent id.

The simulator
-------------
The problem: real WhatsApp messages cannot reach us yet (the Meta app is not
live), and even when they can, an owner wants to try a welcome message without
messaging a real customer.

The simulator builds a message exactly as Meta would send it and runs it
through the real pipeline: the same parsing, storage, decision engine and
outbound records as a real chat. Only the very last step, the call to Meta, is
replaced by a recorder. Simulated chats belong to pretend customers whose
numbers start with "sim-", are marked is_simulated, and are always sent with
the recorder (outbound.py checks this itself, so no other code path can send
them for real). The route refuses to run in production.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session_factory, get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user
from app.models.admin_user import AdminUser
from app.models.agent import Agent
from app.models.sales import SalesContact, SalesConversation, SalesMessage, SalesSettings
from app.routes.reminders import _require_agent
from app.schemas.sales import (
    ApplyPreset,
    ConversationView,
    MessageView,
    PresetView,
    SalesSettingsUpdate,
    SalesSettingsView,
    SimulateRequest,
    SimulateResult,
)
from app.services.sales.config import (
    SalesConfig,
    list_presets,
    load_preset,
    read_config,
    validate_config,
)
from app.services.sales.inbound import ingest_change
from app.services.sales.outbound import own_whatsapp, window_open
from app.services.sales.processor import process_conversation
from app.services.sales.sender import RecordingSender

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Sales Assistant"])

# The parts of a config a preset replaces. Everything else — the business's
# name, welcome text, tone — is the owner's and is kept.
_PRESET_KEYS = (
    "offering_kinds", "offering_attributes", "lead_fields",
    "pipeline_stages", "qualification_rules",
)


async def _require_sales_agent(agent_id: UUID, user: AdminUser, db: AsyncSession) -> Agent:
    agent = await _require_agent(agent_id, user, db)
    if agent.type != "sales":
        raise HTTPException(status_code=409, detail="This agent is not a sales assistant.")
    return agent


def _settings_view(agent: Agent, row: SalesSettings | None) -> SalesSettingsView:
    cfg = read_config(row.config if row else None)
    wa = own_whatsapp(agent)
    return SalesSettingsView(
        agent_id=agent.id,
        config=cfg.model_dump(mode="json"),
        whatsapp_ready=wa.ready,
        whatsapp_reason=None if wa.ready else wa.reason,
    )


@router.get("/sales/presets", response_model=list[PresetView], response_model_by_alias=True)
async def presets(current_user: AdminUser = Depends(get_current_user)):
    return [PresetView(**p) for p in list_presets()]


@router.get("/agents/{agent_id}/sales/settings", response_model=SalesSettingsView)
async def get_settings_route(
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_sales_agent(agent_id, current_user, db)
    return _settings_view(agent, await db.get(SalesSettings, agent.id))


@router.put("/agents/{agent_id}/sales/settings", response_model=SalesSettingsView)
async def save_settings(
    payload: SalesSettingsUpdate,
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_sales_agent(agent_id, current_user, db)
    try:
        cfg = validate_config(payload.config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if cfg.welcome_saved_message_id:
        from app.services.sales.saved_messages import saved_of

        if await saved_of(db, agent.id, cfg.welcome_saved_message_id) is None:
            raise HTTPException(status_code=422, detail="The welcome must be one of this business's saved messages.")
    await move_leads_for_new_stages(db, agent.id, cfg, payload.stage_moves, current_user)
    row = await _save(db, agent, cfg)
    logger.info("sales_settings_saved", agent_id=str(agent.id), by=str(current_user.id))
    return _settings_view(agent, row)


@router.post("/agents/{agent_id}/sales/settings/apply-preset", response_model=SalesSettingsView)
async def apply_preset(
    payload: ApplyPreset,
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_sales_agent(agent_id, current_user, db)
    try:
        preset = load_preset(payload.preset)
    except KeyError:
        raise HTTPException(status_code=404, detail="No such preset.") from None
    row = await db.get(SalesSettings, agent.id)
    current = read_config(row.config if row else None).model_dump(mode="json")
    replaced = preset.model_dump(mode="json")
    for key in _PRESET_KEYS:
        current[key] = replaced[key]
    new_cfg = SalesConfig.model_validate(current)
    await move_leads_for_new_stages(db, agent.id, new_cfg, payload.stage_moves, current_user)
    row = await _save(db, agent, new_cfg)
    logger.info("sales_preset_applied", agent_id=str(agent.id), preset=payload.preset)
    return _settings_view(agent, row)


async def move_leads_for_new_stages(db: AsyncSession, agent_id, cfg: SalesConfig, moves: dict[str, str],
                                    user: AdminUser) -> int:
    """Never let a settings change leave leads in a stage that no longer exists.

    The problem: the owner deletes "Site visit" while 4 leads sit in it. Those
    leads would vanish from every stage column and every rule. So a stage
    that still has leads can only be removed together with a choice of where
    they go, and each moved lead records the move in its history. Changing the
    kind of a stage that has leads (open to won, say) is refused: it would turn
    open leads into sales nobody confirmed.
    """
    from sqlalchemy import func

    from app.models.sales import SalesLead
    from app.services.sales import leads as leads_mod

    in_use = (await db.execute(select(SalesLead.stage, SalesLead.stage_kind, func.count())
                               .where(SalesLead.agent_id == agent_id)
                               .group_by(SalesLead.stage, SalesLead.stage_kind))).all()
    new = {s.key: s for s in cfg.pipeline_stages}
    missing, changed = [], []
    for stage, kind, n in in_use:
        if stage in new:
            if new[stage].kind != kind:
                changed.append({"stage": stage, "label": new[stage].label, "kind": kind,
                                "new_kind": new[stage].kind, "leads": n})
        elif stage not in moves:
            missing.append({"stage": stage, "kind": kind, "leads": n})
    if changed:
        c = changed[0]
        raise HTTPException(status_code=409, detail={
            "code": "stage_kind_in_use", "stages": changed,
            "message": f"\"{c['label']}\" has {c['leads']} lead(s) marked {c['kind']}. Its kind can't change to "
                       f"{c['new_kind']} while they are in it. Add a new stage instead, or move them first."})
    if missing:
        raise HTTPException(status_code=409, detail={
            "code": "stage_in_use", "stages": missing,
            "message": "Some stages you removed still have leads. Choose where those leads should go."})
    moved = 0
    now = datetime.now(timezone.utc)
    real_user = await db.get(AdminUser, user.id) if getattr(user, "id", None) else None
    actor = leads_mod.Actor("owner", real_user.id if real_user else None,
                            (real_user.full_name or real_user.email) if real_user else "Owner")
    for old, target in moves.items():
        rows = (await db.execute(select(SalesLead).where(SalesLead.agent_id == agent_id,
                                                         SalesLead.stage == old))).scalars().all()
        if not rows or old in new:
            continue
        to = new.get(target)
        if to is None:
            raise HTTPException(status_code=422, detail=f"\"{target}\" is not one of the new stages.")
        for lead in rows:
            if lead.stage_kind != to.kind:
                raise HTTPException(status_code=422, detail=(
                    f"Leads in \"{old}\" are {lead.stage_kind}. They can only move to a stage of the same kind, "
                    f"not to \"{to.label}\" ({to.kind})."))
            lead.stage, lead.stage_changed_at = to.key, now
            leads_mod.activity(db, lead, "stage", actor, now, {"from": old, "to": to.key,
                                                              "reason": "stage removed from the pipeline"})
            moved += 1
    if moved:
        logger.info("sales_leads_moved_for_pipeline_change", agent_id=str(agent_id), moved=moved)
    return moved


async def _save(db: AsyncSession, agent: Agent, cfg: SalesConfig) -> SalesSettings:
    row = await db.get(SalesSettings, agent.id)
    if row is None:
        row = SalesSettings(agent_id=agent.id, config={})
        db.add(row)
    row.config = cfg.model_dump(mode="json")
    row.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(row)
    return row


def _message_view(m: SalesMessage) -> MessageView:
    p = m.payload or {}
    facts = [
        {k: i.get(k) for k in ("name", "final_price", "original_price", "offer", "availability", "price")
         if i.get(k) is not None}
        for i in ((p.get("facts") or {}).get("offerings") or [])
    ]
    return MessageView(
        id=m.id, direction=m.direction, sender=m.sender, kind=m.kind, body=m.body,
        status=m.status, error=m.error, created_at=m.created_at, sent_at=m.sent_at,
        delivered_at=m.delivered_at, read_at=m.read_at,
        buttons=p.get("buttons") or [], media=p.get("media"),
        saved_message_name=p.get("saved_message_name"),
        tapped_button_id=p.get("button_id") if m.direction == "in" else None,
        facts=facts,
        sent_by=(p.get("sent_by") or {}).get("name") if m.sender == "human" else None,
        error_code=m.error_code,
    )


@router.get("/agents/{agent_id}/sales/conversations", response_model=list[ConversationView])
async def list_conversations(
    agent_id: UUID,
    limit: int = 50,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_sales_agent(agent_id, current_user, db)
    now = datetime.now(timezone.utc)
    rows = (
        await db.execute(
            select(SalesConversation, SalesContact)
            .join(SalesContact, SalesContact.id == SalesConversation.contact_id)
            .where(SalesConversation.agent_id == agent.id, SalesContact.agent_id == agent.id)
            .order_by(SalesConversation.updated_at.desc())
            .limit(max(1, min(limit, 200)))
        )
    ).all()
    from app.models.sales import SalesCampaign

    names = dict((await db.execute(select(SalesCampaign.id, SalesCampaign.name)
                                   .where(SalesCampaign.agent_id == agent.id))).all())
    return [
        ConversationView(
            id=c.id, contact_id=p.id, customer_number=p.wa_id, customer_name=p.profile_name,
            mode=c.mode, is_simulated=c.is_simulated, opted_out=p.opted_out_at is not None,
            needs_attention=c.needs_attention, attention_reason=c.attention_reason,
            unread_count=c.unread_count, last_inbound_at=c.last_inbound_at,
            last_outbound_at=c.last_outbound_at,
            window_open=window_open(c.last_inbound_at, now), updated_at=c.updated_at,
            campaign_id=c.campaign_id, campaign_name=names.get(c.campaign_id),
            acquisition_source=p.acquisition_source, acquisition_campaign_id=p.acquisition_campaign_id,
        )
        for c, p in rows
    ]


@router.get(
    "/agents/{agent_id}/sales/conversations/{conversation_id}/messages",
    response_model=list[MessageView],
)
async def conversation_messages(
    agent_id: UUID,
    conversation_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_sales_agent(agent_id, current_user, db)
    conversation = (
        await db.execute(
            select(SalesConversation).where(
                SalesConversation.id == conversation_id, SalesConversation.agent_id == agent.id
            )
        )
    ).scalar_one_or_none()
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    rows = (
        await db.execute(
            select(SalesMessage)
            .where(SalesMessage.conversation_id == conversation.id, SalesMessage.agent_id == agent.id)
            .order_by(SalesMessage.created_at)
            .limit(500)
        )
    ).scalars().all()
    return [_message_view(m) for m in rows]


def _simulated_value(phone_number_id: str, req: SimulateRequest, now: datetime) -> tuple[dict, str]:
    """A webhook `value` exactly as Meta shapes it, from a pretend customer."""
    wa_id = f"sim-{req.customer}"
    message_id = f"sim.{uuid.uuid4().hex}"
    message: dict = {"from": wa_id, "id": message_id, "timestamp": str(int(now.timestamp()))}
    if req.button_id:
        message["type"] = "interactive"
        message["interactive"] = {
            "type": "button_reply",
            "button_reply": {"id": req.button_id, "title": req.button_title or req.button_id},
        }
    else:
        message["type"] = "text"
        message["text"] = {"body": req.text or ""}
    if req.ad_id:
        # The shape Meta uses for a click-to-WhatsApp ad.
        message["referral"] = {"source_type": "ad", "source_id": req.ad_id,
                               "source_url": "https://example.test/simulated-ad", "headline": "Simulated ad"}
    value = {
        "messaging_product": "whatsapp",
        "metadata": {"phone_number_id": phone_number_id},
        "contacts": [{"wa_id": wa_id, "profile": {"name": req.customer_name}}],
        "messages": [message],
    }
    return value, message_id


@router.post("/agents/{agent_id}/sales/simulate", response_model=SimulateResult)
async def simulate(
    payload: SimulateRequest,
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if get_settings().is_production:
        raise HTTPException(status_code=403, detail="The simulator is switched off in production.")
    if not payload.text and not payload.button_id:
        raise HTTPException(status_code=422, detail="Type a message or choose a button.")
    agent = await _require_sales_agent(agent_id, current_user, db)

    now = datetime.now(timezone.utc)
    wa = own_whatsapp(agent)
    phone_number_id = wa.settings.phone_number_id if wa.ready else "simulator"
    value, _ = _simulated_value(phone_number_id, payload, now)

    result = await ingest_change(
        db, agent_id=agent.id, phone_number_id=phone_number_id, value=value,
        simulated=True, now=now,
    )
    await db.commit()
    if not result.conversation_ids:
        raise HTTPException(status_code=422, detail="That message was not stored.")
    conversation_id = next(iter(result.conversation_ids))

    # The real processor, with the recorder in place of Meta. The AI is the
    # real one (DeepSeek), so the owner sees what customers will see.
    try:
        from app.redis_client import get_redis_sync

        redis = get_redis_sync()
    except Exception:  # noqa: BLE001 — memory rebuilds from Postgres without it
        redis = None
    report = await process_conversation(
        async_session_factory, conversation_id, sender=RecordingSender(), redis=redis, now=now
    )

    async with async_session_factory() as fresh:
        conversation = (
            await fresh.execute(
                select(SalesConversation).where(
                    SalesConversation.id == conversation_id, SalesConversation.agent_id == agent.id
                )
            )
        ).scalar_one()
        replies = (
            await fresh.execute(
                select(SalesMessage)
                .where(SalesMessage.conversation_id == conversation_id,
                       SalesMessage.direction == "out", SalesMessage.created_at >= now)
                .order_by(SalesMessage.created_at, SalesMessage.id)
            )
        ).scalars().all()
        contact = await fresh.get(SalesContact, conversation.contact_id)
        # Phase 4: what the customer told us lives in the lead now; questions
        # for the owner are escalations.
        from app.services.sales import leads as leads_service

        lead = await leads_service.current_lead(fresh, conversation)
        captured = {k: v.get("value") for k, v in ((lead.fields if lead else None) or {}).items()}
        open_qs = [{"question": e.question, "reason": e.reason, "at": e.first_raised_at.isoformat()}
                   for e in await leads_service.open_escalations(fresh, agent.id, conversation_id)]

    logger.info("sales_simulated", agent_id=str(agent.id), handled=report.handled,
                replies=len(replies))
    return SimulateResult(
        conversation_id=conversation_id,
        replies=[_message_view(m) for m in replies],
        needs_attention=conversation.needs_attention,
        attention_reason=conversation.attention_reason,
        opted_out=contact.opted_out_at is not None,
        ai_used=report.ai_runs > 0,
        escalated=report.escalated,
        captured_details=captured or None,
        open_questions=open_qs,
        context_source=report.context_source,
    )
