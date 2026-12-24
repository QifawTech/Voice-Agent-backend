"""
Sales Assistant, phase 5: templates, consent, follow-ups and broadcasts.

Every route is scoped to one sales agent the caller may see
(_require_sales_agent), and every row is read with that agent's id: one
business can never see, fill, schedule or cancel another's. Anything that
sends to many people, or changes what a customer agreed to, needs a role that
manages the business.

Nothing here sends to WhatsApp directly. Messages are queued; the sales
worker sends them, after checking each one again.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user, require_role
from app.models.admin_user import AdminUser
from app.models.sales import (
    SalesCampaign,
    SalesContact,
    SalesConversation,
    SalesLead,
    SalesMedia,
    SalesMessage,
    SalesOffering,
    SalesSavedMessage,
    SalesSettings,
)
from app.models.sales_automation import (
    SalesBroadcast,
    SalesBroadcastRecipient,
    SalesFollowup,
    SalesFollowupRule,
    SalesTemplate,
)
from app.routes.sales import _require_sales_agent
from app.services.sales import automation, broadcasts, consent, followups, inbox, leads, templates
from app.services.sales import scope as scope_mod
from app.services.sales.config import SalesConfig, read_config
from app.services.sales.outbound import SERVICE_WINDOW, own_whatsapp, queue_message, window_open

router = APIRouter(prefix="/api/v1/agents/{agent_id}/sales", tags=["Sales Assistant — follow-ups and broadcasts"])
logger = get_logger(__name__)
MANAGERS = ("super_admin", "tenant_admin")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _cfg(db, agent_id) -> SalesConfig:
    row = await db.get(SalesSettings, agent_id)
    return read_config(row.config if row else None)


def _uuid(value, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        raise HTTPException(status_code=404, detail=f"No such {what} for this business.") from None


def _name(user) -> str:
    return getattr(user, "full_name", None) or getattr(user, "email", "") or "Owner"


async def _real_user_id(db, user):
    return user.id if await db.get(AdminUser, user.id) is not None else None


# ================================================================ templates


def _slot_view(s: templates.Slot) -> dict:
    return {"key": s.key, "part": s.part, "name": s.name, "kind": s.kind, "example": s.example}


def _template_view(row, mapping: SalesTemplate | None) -> dict:
    parsed = templates.parse(row)
    issues = templates.problems(row, mapping)
    lost = templates.missing_slots(parsed, mapping.variables if mapping else {})
    return {
        "name": row.name, "language": row.language, "status": row.status, "category": row.category,
        "rejected_reason": row.rejected_reason, "synced_at": row.synced_at,
        "header_format": parsed.header_format, "header_text": parsed.header_text, "body": parsed.body,
        "footer": parsed.footer,
        "buttons": [{**b, "default_action": templates.default_action(b["text"])["type"]} if b["type"] == "QUICK_REPLY"
                    else b for b in parsed.buttons], "slots": [_slot_view(s) for s in parsed.slots],
        "example_text": templates.example_view(parsed),
        "mapping": None if mapping is None else {
            "id": str(mapping.id), "variables": mapping.variables or {}, "button_actions": mapping.button_actions or {},
            "enabled": mapping.enabled, "updated_at": mapping.updated_at},
        "problems": [{"code": c, "message": m} for c, m in issues],
        "unmapped": lost,
        # Ready to send: approved, switched on, every blank has a value.
        "usable": not issues and mapping is not None and not lost,
    }


@router.get("/templates")
async def list_templates(agent_id: UUID, current_user: AdminUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    cat = await templates.catalog(db, agent)
    from app.services.whatsapp_approvals import sync_state

    state = await sync_state(db, cat.account) if cat.account else None
    sources = [{"value": k, "label": v} for k, v in templates.FIXED_SOURCES.items()]
    sources += [{"value": f"lead.{f.key}", "label": f"Lead detail: {f.label}"} for f in cfg.lead_fields]
    media = (await db.execute(select(SalesMedia.id, SalesMedia.filename, SalesMedia.kind).where(
        SalesMedia.agent_id == agent.id).order_by(SalesMedia.created_at.desc()).limit(200))).all()
    wa = own_whatsapp(agent)
    return {
        "account": cat.account, "synced_at": cat.synced_at, "sync_state": state,
        "whatsapp_ready": wa.ready, "whatsapp_reason": None if wa.ready else wa.reason,
        "note": ("Templates are written and approved in Meta's WhatsApp Manager. This page reads them from Meta "
                 "and lets you choose what fills each blank. A saved message is different: your own text, sent "
                 "only while the customer's 24-hour window is open."),
        "templates": [_template_view(r, cat.mappings.get((r.name, r.language))) for r in cat.rows],
        "sources": sources,
        "media": [{"id": str(m.id), "filename": m.filename, "kind": m.kind} for m in media],
        "button_actions": [
            {"value": "ask_ai", "label": "Let the assistant answer"},
            {"value": "send_saved_message", "label": "Send a saved message"},
            {"value": "request_human", "label": "Pass to a person"},
            {"value": "opt_in_marketing", "label": "Customer agrees to offers"},
            {"value": "stop_promotions", "label": "Stop promotions only"},
            {"value": "opt_out", "label": "Stop all messages (STOP)"},
        ],
    }


@router.post("/templates/sync")
async def sync_templates(agent_id: UUID, current_user: AdminUser = Depends(require_role(*MANAGERS)),
                         db: AsyncSession = Depends(get_db)):
    """Read this business's templates from Meta. Read-only at Meta; never the platform's account."""
    agent = await _require_sales_agent(agent_id, current_user, db)
    wa = own_whatsapp(agent)
    if not wa.ready:
        raise HTTPException(status_code=409, detail=wa.reason)
    s = wa.settings
    if not s.business_account_id:
        raise HTTPException(status_code=409, detail="Add this business's WhatsApp Business Account ID in Channel "
                                                    "config first. Templates are approved per account.")
    from app.services import whatsapp_approvals

    try:
        report = await whatsapp_approvals.sync_and_record(
            db, business_account_id=s.business_account_id, access_token=s.access_token, api_version=s.api_version,
            timeout=s.timeout, trigger="manual")
    except whatsapp_approvals.SyncError as exc:
        raise HTTPException(status_code=502, detail=f"{exc} The last good list is kept.") from exc
    return {"templates": report.templates, "approved": report.approved, "synced_at": report.synced_at}


class MappingIn(BaseModel):
    name: str = Field(max_length=512)
    language: str = Field(max_length=15)
    variables: dict[str, dict[str, Any]] = Field(default_factory=dict)
    button_actions: dict[str, dict[str, Any]] = Field(default_factory=dict)
    enabled: bool = True


async def _owned_sets(db, agent_id) -> tuple[set, set, set, set]:
    camps = {str(i) for i in (await db.execute(select(SalesCampaign.id).where(
        SalesCampaign.agent_id == agent_id))).scalars().all()}
    media = {str(i) for i in (await db.execute(select(SalesMedia.id).where(
        SalesMedia.agent_id == agent_id))).scalars().all()}
    saved = {str(i) for i in (await db.execute(select(SalesSavedMessage.id).where(
        SalesSavedMessage.agent_id == agent_id))).scalars().all()}
    offs = {str(i) for i in (await db.execute(select(SalesOffering.id).where(
        SalesOffering.agent_id == agent_id))).scalars().all()}
    return camps, media, saved, offs


@router.put("/templates/mapping")
async def save_mapping(agent_id: UUID, body: MappingIn, current_user: AdminUser = Depends(require_role(*MANAGERS)),
                       db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    row = await templates.meta_row(db, agent, body.name, body.language)
    if row is None:
        raise HTTPException(status_code=404, detail="Meta does not list that template on this business's account. "
                                                    "Sync templates first.")
    camps, media, saved, _ = await _owned_sets(db, agent.id)
    for a in body.button_actions.values():
        if a.get("type") == "send_saved_message" and str(a.get("saved_message_id") or "") not in saved:
            raise HTTPException(status_code=422, detail="That saved message is not this business's.")
    try:
        clean = templates.validate_mapping(templates.parse(row), body.variables, body.button_actions, cfg,
                                           campaign_ids=camps, media_ids=media)
    except templates.TemplateError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    mapping = (await db.execute(select(SalesTemplate).where(
        SalesTemplate.agent_id == agent.id, SalesTemplate.name == body.name,
        SalesTemplate.language == body.language))).scalar_one_or_none()
    if mapping is None:
        mapping = SalesTemplate(agent_id=agent.id, name=body.name, language=body.language)
        db.add(mapping)
    mapping.variables, mapping.button_actions, mapping.enabled = clean["variables"], clean["button_actions"], body.enabled
    mapping.updated_at = _now()
    await db.commit()
    await db.refresh(mapping)
    return _template_view(row, mapping)


class PreviewIn(BaseModel):
    conversation_id: UUID | None = None
    overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)


async def _context_for(db, agent_id, cfg: SalesConfig, conversation_id) -> tuple[templates.Context, Any]:
    if conversation_id is None:
        return templates.preview_context_for(cfg), None
    conv = (await db.execute(select(SalesConversation).where(
        SalesConversation.id == conversation_id, SalesConversation.agent_id == agent_id))).scalar_one_or_none()
    if conv is None:
        raise HTTPException(status_code=404, detail="No such conversation for this business.")
    contact = await db.get(SalesContact, conv.contact_id)
    lead = await db.get(SalesLead, conv.lead_id) if conv.lead_id else None
    cid = (lead.current_campaign_id or lead.first_campaign_id) if lead else None
    campaign = await db.get(SalesCampaign, cid) if cid else None
    return templates.Context(cfg=cfg, contact=contact, lead=lead, campaign=campaign), conv


@router.post("/templates/{template_id}/preview")
async def preview_template(agent_id: UUID, template_id: UUID, body: PreviewIn,
                           current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    mapping = await templates.get_mapping(db, agent.id, template_id)
    if mapping is None:
        raise HTTPException(status_code=404, detail="No such template for this business.")
    row = await templates.meta_row(db, agent, mapping.name, mapping.language)
    ctx, _ = await _context_for(db, agent.id, cfg, body.conversation_id)
    issues = templates.problems(row, mapping)
    try:
        filled = templates.fill(row, mapping, ctx, overrides=body.overrides or None) if row else None
    except templates.TemplateError as exc:
        return {"ok": False, "code": exc.code, "message": str(exc),
                "problems": [{"code": c, "message": m} for c, m in issues]}
    return {"ok": not issues, "text": filled.text if filled else "", "values": filled.values if filled else {},
            "buttons": filled.buttons if filled else [], "header_media_id": filled.header_media_id if filled else None,
            "problems": [{"code": c, "message": m} for c, m in issues],
            "example_customer": body.conversation_id is None}


class SendTemplateIn(BaseModel):
    template_id: UUID
    client_id: str = Field(min_length=4, max_length=120)
    overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)


@router.post("/conversations/{conversation_id}/send-template")
async def send_template(agent_id: UUID, conversation_id: UUID, body: SendTemplateIn,
                        current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """
    A person sends an approved template from the inbox. Works whether or not
    the 24-hour window is open. A MARKETING template needs the customer's
    consent; nothing goes to a customer who sent STOP. Sending by hand takes
    the chat over, like any reply from a person.
    """
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    now = _now()
    try:
        conv, contact = await inbox.lock_chat(db, agent.id, conversation_id)
    except inbox.InboxError:
        raise HTTPException(status_code=404, detail="No such conversation for this business.") from None
    if contact.opted_out_at is not None:
        raise HTTPException(status_code=409, detail={"code": "opted_out", "message": "This customer sent STOP. "
                                                     "Templates are not sent to them. They can still write to you."})
    simulated = scope_mod.is_test(conv, contact)
    if not simulated and not own_whatsapp(agent).ready:
        raise HTTPException(status_code=409, detail={"code": "not_connected", "message": own_whatsapp(agent).reason})
    mapping = await templates.get_mapping(db, agent.id, body.template_id)
    if mapping is None:
        raise HTTPException(status_code=404, detail="No such template for this business.")
    row = await templates.meta_row(db, agent, mapping.name, mapping.language)
    issues = templates.problems(row, mapping)
    if issues:
        raise HTTPException(status_code=409, detail={"code": issues[0][0], "message": issues[0][1]})
    if templates.is_marketing(row) and not consent.can_promote(contact):
        raise HTTPException(status_code=409, detail={"code": "no_marketing_consent", "message":
                            "Meta files this template as MARKETING, and this customer has not agreed to offers. "
                            "Choose a utility template, or record their consent first."})
    ctx, _ = await _context_for(db, agent.id, cfg, conv.id)
    try:
        filled = templates.fill(row, mapping, ctx, overrides=body.overrides or None)
    except templates.TemplateError as exc:
        raise HTTPException(status_code=422, detail={"code": exc.code, "message": str(exc)}) from None
    actor = leads.Actor("owner", await _real_user_id(db, current_user), _name(current_user))
    took_over = False
    if conv.mode != "human" or conv.taken_over_by is None:
        await inbox.take_over(db, conv, actor, now)
        took_over = True
    key = f"manual:{body.client_id[:120]}"
    record = {"template": {"name": row.name, "language": row.language, "category": row.category,
                           "id": str(mapping.id)},
              "buttons": [{"title": b["title"]} for b in filled.buttons if b["type"] == "QUICK_REPLY"],
              "sent_by": {"user_id": str(actor.user_id) if actor.user_id else None, "name": actor.name}}
    msg_id = await queue_message(db, agent_id=agent.id, conversation_id=conv.id, wire=filled.wire, kind="template",
                                 body=filled.text, sender="human", dedupe_key=key, record=record, now=now)
    if msg_id is None:
        msg_id = (await db.execute(select(SalesMessage.id).where(SalesMessage.conversation_id == conv.id,
                                                                 SalesMessage.dedupe_key == key))).scalar_one()
    await db.commit()
    try:
        from app.redis_client import get_redis_sync
        from app.services.sales import queue as sales_queue

        await sales_queue.push(get_redis_sync(), str(conv.id))
    except Exception:  # noqa: BLE001 — the worker's sweep finds it anyway
        pass
    return {"message_id": str(msg_id), "took_over": took_over, "text": filled.text}


# ================================================================ consent


def _consent_view(contact: SalesContact, events) -> dict:
    st = consent.state_of(contact)
    return {"contact_id": str(contact.id), "marketing": st.marketing, "opted_out": st.opted_out, "label": st.label,
            "since": st.since, "source": st.source,
            "history": [{"at": e.at, "status": e.status, "source": e.source, "scope": e.scope, "evidence": e.evidence,
                         "reason": e.reason, "by": e.by_name} for e in events]}


async def _contact(db, agent_id, contact_id) -> SalesContact:
    c = (await db.execute(select(SalesContact).where(SalesContact.id == contact_id,
                                                     SalesContact.agent_id == agent_id))).scalar_one_or_none()
    if c is None:
        raise HTTPException(status_code=404, detail="No such customer for this business.")
    return c


@router.get("/contacts/{contact_id}/consent")
async def get_consent(agent_id: UUID, contact_id: UUID, current_user: AdminUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    c = await _contact(db, agent.id, contact_id)
    return _consent_view(c, await consent.history(db, c.id))


class ConsentIn(BaseModel):
    action: Literal["grant", "revoke"]
    evidence: str = Field(default="", max_length=2000)
    scope: str = Field(default="", max_length=300)


@router.post("/contacts/{contact_id}/consent")
async def record_consent(agent_id: UUID, contact_id: UUID, body: ConsentIn,
                         current_user: AdminUser = Depends(require_role(*MANAGERS)), db: AsyncSession = Depends(get_db)):
    """
    The owner records consent the customer gave elsewhere (a signed form, a
    call), or withdraws it. A grant needs evidence: "they said yes on the
    phone" is not enough to send promotions on.
    """
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    c = await _contact(db, agent.id, contact_id)
    now = _now()
    uid = await _real_user_id(db, current_user)
    if body.action == "grant":
        if len(body.evidence.strip()) < 10:
            raise HTTPException(status_code=422, detail="Say where and how the customer agreed (for example "
                                                        "“Signed the offers form at the shop on 12 Dec”).")
        scope = body.scope.strip() or cfg.automation.consent_scope.replace("{business_name}", cfg.business.name)
        try:
            consent.grant(db, c, source="owner_recorded", scope=scope, evidence=body.evidence.strip(), now=now,
                          by_user_id=uid, by_name=_name(current_user))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
    else:
        consent.revoke(db, c, source="owner_revoked", reason=body.evidence.strip() or "Withdrawn by the owner",
                       now=now, by_user_id=uid, by_name=_name(current_user))
        await automation.on_opt_out(db, c, now, marketing_only=True)
    await db.commit()
    logger.info("sales_consent_recorded", agent_id=str(agent.id), contact_id=str(c.id), action=body.action)
    return _consent_view(c, await consent.history(db, c.id))


# ================================================================ follow-up rules


class RuleIn(BaseModel):
    name: str = Field(max_length=120)
    enabled: bool = False
    trigger: str
    delay_minutes: int = 1440
    date_field: str = ""
    at_time: str = "10:00"
    stages: list[str] = Field(default_factory=list)
    campaign_ids: list[str] = Field(default_factory=list)
    purpose: str = "service"
    saved_message_id: str | None = None
    template_id: str | None = None
    max_attempts: int = 1
    cancel_on_reply: bool | None = None
    confirmed_date_only: bool = True
    quiet_start: str = ""
    quiet_end: str = ""


def _rule_view(r: SalesFollowupRule, counts: dict | None = None) -> dict:
    return {"id": str(r.id), "name": r.name, "enabled": r.enabled, "trigger": r.trigger,
            "trigger_words": followups.TRIGGER_WORDS.get(r.trigger, r.trigger), "delay_minutes": r.delay_minutes,
            "date_field": r.date_field, "at_time": r.at_time, "stages": r.stages or [],
            "campaign_ids": r.campaign_ids or [], "purpose": r.purpose,
            "saved_message_id": str(r.saved_message_id) if r.saved_message_id else None,
            "template_id": str(r.template_id) if r.template_id else None, "max_attempts": r.max_attempts,
            "cancel_on_reply": r.cancel_on_reply, "confirmed_date_only": r.confirmed_date_only,
            "active_since": r.active_since, "quiet_start": r.quiet_start, "quiet_end": r.quiet_end,
            "created_at": r.created_at, "updated_at": r.updated_at, "counts": counts or {}}


async def _template_categories(db, agent) -> dict[str, str]:
    cat = await templates.catalog(db, agent)
    rows = {(r.name, r.language): r for r in cat.rows}
    return {str(m.id): ((rows.get(k).category or "") if rows.get(k) else "").upper() for k, m in cat.mappings.items()}


async def _clean_rule(db, agent, cfg, body: RuleIn) -> dict:
    camps, _, saved, _ = await _owned_sets(db, agent.id)
    data = body.model_dump()
    if data.get("cancel_on_reply") is None:
        data.pop("cancel_on_reply")
    try:
        return followups.validate_rule(data, cfg, saved_ids=saved, templates=await _template_categories(db, agent),
                                       campaign_ids=camps)
    except followups.RuleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _apply_rule(rule: SalesFollowupRule, clean: dict) -> None:
    for k in ("name", "enabled", "trigger", "delay_minutes", "date_field", "at_time", "stages", "campaign_ids",
              "purpose", "max_attempts", "cancel_on_reply", "confirmed_date_only", "quiet_start", "quiet_end"):
        setattr(rule, k, clean[k])
    rule.saved_message_id = uuid.UUID(clean["saved_message_id"]) if clean["saved_message_id"] else None
    rule.template_id = uuid.UUID(clean["template_id"]) if clean["template_id"] else None


@router.get("/followup-rules")
async def list_rules(agent_id: UUID, current_user: AdminUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    rules = (await db.execute(select(SalesFollowupRule).where(SalesFollowupRule.agent_id == agent.id)
                              .order_by(SalesFollowupRule.created_at))).scalars().all()
    counts: dict = {}
    for rid, status, n in (await db.execute(select(SalesFollowup.rule_id, SalesFollowup.status, func.count())
                                            .where(SalesFollowup.agent_id == agent.id)
                                            .group_by(SalesFollowup.rule_id, SalesFollowup.status))).all():
        counts.setdefault(rid, {})[status] = n
    return {"rules": [_rule_view(r, counts.get(r.id)) for r in rules],
            "triggers": [{"value": k, "label": v} for k, v in followups.TRIGGER_WORDS.items()]}


@router.post("/followup-rules", status_code=201)
async def create_rule(agent_id: UUID, body: RuleIn, current_user: AdminUser = Depends(require_role(*MANAGERS)),
                      db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    clean = await _clean_rule(db, agent, cfg, body)
    rule = SalesFollowupRule(agent_id=agent.id)
    _apply_rule(rule, clean)
    followups.set_active_since(rule, None, _now())
    db.add(rule)
    await db.commit()
    await db.refresh(rule)
    return _rule_view(rule)


async def _rule(db, agent_id, rule_id) -> SalesFollowupRule:
    r = (await db.execute(select(SalesFollowupRule).where(SalesFollowupRule.id == rule_id,
                                                          SalesFollowupRule.agent_id == agent_id))).scalar_one_or_none()
    if r is None:
        raise HTTPException(status_code=404, detail="No such follow-up rule for this business.")
    return r


@router.put("/followup-rules/{rule_id}")
async def update_rule(agent_id: UUID, rule_id: UUID, body: RuleIn,
                      current_user: AdminUser = Depends(require_role(*MANAGERS)), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    rule = await _rule(db, agent.id, rule_id)
    clean = await _clean_rule(db, agent, cfg, body)
    before = followups.timing_of(rule)
    _apply_rule(rule, clean)
    rule.updated_at = _now()
    followups.set_active_since(rule, before, rule.updated_at)
    if not rule.enabled:
        await db.flush()
        await followups.sweep(db, rule.updated_at, agent_id=agent.id)
    await db.commit()
    await db.refresh(rule)
    return _rule_view(rule)


@router.delete("/followup-rules/{rule_id}", status_code=204)
async def delete_rule(agent_id: UUID, rule_id: UUID, current_user: AdminUser = Depends(require_role(*MANAGERS)),
                      db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    rule = await _rule(db, agent.id, rule_id)
    used = (await db.execute(select(func.count()).select_from(SalesFollowup).where(
        SalesFollowup.rule_id == rule.id))).scalar_one()
    if used:
        raise HTTPException(status_code=409, detail="This rule has already planned follow-ups. Switch it off "
                                                    "instead, so their history is kept.")
    await db.delete(rule)
    await db.commit()


@router.get("/followups")
async def list_followups(agent_id: UUID, status: str | None = None, rule_id: UUID | None = None,
                         conversation_id: UUID | None = None, data: scope_mod.DataScope | Literal["all"] = "all",
                         limit: int = 100, current_user: AdminUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    q = (select(SalesFollowup, SalesFollowupRule.name, SalesContact.profile_name, SalesContact.wa_id)
         .join(SalesFollowupRule, SalesFollowupRule.id == SalesFollowup.rule_id)
         .join(SalesContact, SalesContact.id == SalesFollowup.contact_id)
         .where(SalesFollowup.agent_id == agent.id))
    if status:
        q = q.where(SalesFollowup.status.in_(status.split(",")))
    if rule_id:
        q = q.where(SalesFollowup.rule_id == rule_id)
    if conversation_id:
        q = q.where(SalesFollowup.conversation_id == conversation_id)
    if data != "all":
        q = q.where(SalesFollowup.contact_id.in_(scope_mod.contacts(agent.id, data)))
    order = SalesFollowup.due_at if status in ("scheduled", "scheduled,claimed") else SalesFollowup.updated_at.desc()
    rows = (await db.execute(q.order_by(order).limit(max(1, min(limit, 500))))).all()
    return {"followups": [{
        "id": str(f.id), "rule_id": str(f.rule_id), "rule": rname, "conversation_id": str(f.conversation_id),
        "lead_id": str(f.lead_id) if f.lead_id else None, "customer": pname or "Customer",
        "test_chat": wa.startswith("sim-"), "attempt": f.attempt, "due_at": f.due_at, "status": f.status,
        "kind": f.kind, "reason_code": f.reason_code, "reason": f.reason, "sent_at": f.sent_at,
        "replied_at": f.replied_at, "reply_match": f.reply_match, "finished_at": f.finished_at, "created_at": f.created_at,
        "message_id": str(f.message_id) if f.message_id else None,
    } for f, rname, pname, wa in rows]}


@router.post("/followups/{followup_id}/cancel")
async def cancel_followup(agent_id: UUID, followup_id: UUID, current_user: AdminUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    f = (await db.execute(select(SalesFollowup).where(SalesFollowup.id == followup_id,
                                                      SalesFollowup.agent_id == agent.id))).scalar_one_or_none()
    if f is None:
        raise HTTPException(status_code=404, detail="No such follow-up for this business.")
    if f.status not in ("scheduled", "claimed"):
        raise HTTPException(status_code=409, detail=f"This follow-up is already {f.status}.")
    # Only this one. The chat's other follow-ups are separate decisions.
    n = await automation.cancel_followups(db, code="owner_cancelled", now=_now(), followup_id=f.id,
                                          reason=f"Cancelled by {_name(current_user)}.")
    await db.commit()
    if not n:
        raise HTTPException(status_code=409, detail="It is being sent right now, so it cannot be cancelled.")
    return {"cancelled": n}


# ================================================================ broadcasts


class BroadcastIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    template_id: UUID | None = None
    audience: dict[str, Any] = Field(default_factory=dict)
    variables: dict[str, dict[str, Any]] = Field(default_factory=dict)
    per_minute: int = Field(default=30, ge=1, le=600)


async def _broadcast(db, agent_id, broadcast_id) -> SalesBroadcast:
    b = (await db.execute(select(SalesBroadcast).where(SalesBroadcast.id == broadcast_id,
                                                       SalesBroadcast.agent_id == agent_id))).scalar_one_or_none()
    if b is None:
        raise HTTPException(status_code=404, detail="No such broadcast for this business.")
    return b


async def _locked_broadcast(db, agent_id, broadcast_id) -> SalesBroadcast:
    b = await broadcasts.for_update(db, broadcast_id, agent_id)
    if b is None:
        raise HTTPException(status_code=404, detail="No such broadcast for this business.")
    return b


async def _broadcast_view(db, b: SalesBroadcast, *, with_stats: bool = True) -> dict:
    mapping = await db.get(SalesTemplate, b.template_id) if b.template_id else None
    out = {"id": str(b.id), "name": b.name, "status": b.status, "template_id": str(b.template_id) if b.template_id else None,
           "template": f"{mapping.name} ({mapping.language})" if mapping else None, "audience": b.audience or {},
           "variables": b.variables or {}, "per_minute": b.per_minute, "scheduled_at": b.scheduled_at,
           "confirmed_by": b.confirmed_by_name, "confirmed_at": b.confirmed_at,
           "confirmed_recipients": b.confirmed_recipients, "confirmed": b.confirmed_snapshot,
           "started_at": b.started_at,
           "completed_at": b.completed_at, "cancelled_at": b.cancelled_at, "created_at": b.created_at}
    if with_stats:
        out["stats"] = await broadcasts.stats(db, b)
    return out


async def _clean_broadcast(db, agent, cfg, body: BroadcastIn) -> dict:
    camps, _, _, offs = await _owned_sets(db, agent.id)
    try:
        aud = broadcasts.clean_audience(body.audience, cfg, campaign_ids=camps, offering_ids=offs)
    except broadcasts.BroadcastError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if body.template_id and await templates.get_mapping(db, agent.id, body.template_id) is None:
        raise HTTPException(status_code=422, detail="That template is not set up for this business.")
    if body.variables and body.template_id:
        mapping = await templates.get_mapping(db, agent.id, body.template_id)
        row = await templates.meta_row(db, agent, mapping.name, mapping.language)
        camps2, media, _, _ = await _owned_sets(db, agent.id)
        try:
            body.variables = templates.validate_mapping(templates.parse(row), body.variables, {}, cfg,
                                                        campaign_ids=camps2, media_ids=media)["variables"]
        except templates.TemplateError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    return aud


@router.get("/broadcasts")
async def list_broadcasts(agent_id: UUID, current_user: AdminUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    rows = (await db.execute(select(SalesBroadcast).where(SalesBroadcast.agent_id == agent.id)
                             .order_by(SalesBroadcast.created_at.desc()).limit(200))).scalars().all()
    return {"broadcasts": [await _broadcast_view(db, b) for b in rows],
            "note": "A broadcast goes OUT to customers who agreed to offers. A campaign is a link or QR code "
                    "customers use to come IN. They are kept separate."}


@router.post("/broadcasts", status_code=201)
async def create_broadcast(agent_id: UUID, body: BroadcastIn,
                           current_user: AdminUser = Depends(require_role(*MANAGERS)), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    aud = await _clean_broadcast(db, agent, cfg, body)
    b = SalesBroadcast(agent_id=agent.id, name=body.name.strip(), template_id=body.template_id, audience=aud,
                       variables=body.variables, per_minute=body.per_minute, status="draft")
    db.add(b)
    await db.commit()
    await db.refresh(b)
    return await _broadcast_view(db, b)


@router.put("/broadcasts/{broadcast_id}")
async def update_broadcast(agent_id: UUID, broadcast_id: UUID, body: BroadcastIn,
                           current_user: AdminUser = Depends(require_role(*MANAGERS)), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    b = await _locked_broadcast(db, agent.id, broadcast_id)
    if b.status != "draft":
        raise HTTPException(status_code=409, detail=f"Only a draft can be changed; this one is {b.status}.")
    b.audience = await _clean_broadcast(db, agent, cfg, body)
    b.name, b.template_id, b.variables, b.per_minute = body.name.strip(), body.template_id, body.variables, body.per_minute
    b.preview = None  # whatever was shown before is not this broadcast any more
    b.updated_at = _now()
    await db.commit()
    return await _broadcast_view(db, b)


@router.get("/broadcasts/{broadcast_id}")
async def get_broadcast(agent_id: UUID, broadcast_id: UUID, current_user: AdminUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    b = await _broadcast(db, agent.id, broadcast_id)
    rows = (await db.execute(
        select(SalesBroadcastRecipient, SalesContact.profile_name, SalesContact.wa_id, SalesMessage.status,
               SalesMessage.delivered_at, SalesMessage.read_at, SalesMessage.error)
        .join(SalesContact, SalesContact.id == SalesBroadcastRecipient.contact_id)
        .outerjoin(SalesMessage, SalesMessage.id == SalesBroadcastRecipient.message_id)
        .where(SalesBroadcastRecipient.broadcast_id == b.id)
        .order_by(SalesBroadcastRecipient.created_at).limit(1000))).all()
    view = await _broadcast_view(db, b)
    view["recipients"] = [{
        "id": str(r.id), "customer": name or "Customer", "test_chat": wa.startswith("sim-"),
        "conversation_id": str(r.conversation_id) if r.conversation_id else None, "status": r.status,
        "message_status": ms, "delivered_at": d, "read_at": rd, "replied_at": r.replied_at,
        "reply_match": r.reply_match, "unsubscribed_at": r.unsubscribed_at, "sent_at": r.sent_at,
        "reason_code": r.reason_code, "reason": r.reason or (err or ""),
    } for r, name, wa, ms, d, rd, err in rows]
    return view


@router.post("/broadcasts/{broadcast_id}/preview")
async def preview_broadcast(agent_id: UUID, broadcast_id: UUID, current_user: AdminUser = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)):
    """
    Who gets it, who does not and why, and what each of the first few will
    read. `preview_token` names exactly this list and content: the
    confirmation must send it back.
    """
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    b = await _locked_broadcast(db, agent.id, broadcast_id)
    try:
        people, token, problem = await broadcasts.preview(db, agent, cfg, b, _now())
    except broadcasts.BroadcastError as exc:
        raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc)}) from None
    template_problem = {"code": problem.code, "message": str(problem)} if problem else None
    matched = len(people)
    eligible = [p for p in people if p.eligible]
    excluded: dict[str, int] = {}
    for p in people:
        if not p.eligible:
            excluded[p.code] = excluded.get(p.code, 0) + 1
    await db.commit()
    return {
        "preview_token": token, "matched": matched, "eligible": len(eligible), "template_problem": template_problem,
        "excluded": [{"code": k, "reason": broadcasts.reason_words(k), "count": v}
                     for k, v in sorted(excluded.items(), key=lambda kv: -kv[1])],
        "recipients": [{"contact_id": str(p.contact.id), "customer": p.contact.profile_name or "Customer",
                        "conversation_id": str(p.conversation.id), "text": p.text} for p in eligible[:20]],
        "left_out": [{"contact_id": str(p.contact.id), "customer": p.contact.profile_name or "Customer",
                      "code": p.code, "reason": p.reason or broadcasts.reason_words(p.code)}
                     for p in people if not p.eligible][:20],
        "data": (b.audience or {}).get("data", "real"),
        "data_note": scope_mod.SCOPE_NOTE[(b.audience or {}).get("data", "real")],
        "throttle": {"per_minute": b.per_minute, "daily_limit": cfg.automation.daily_limit,
                     "quiet_hours": f"{cfg.automation.quiet_start}–{cfg.automation.quiet_end}"},
    }


class ScheduleIn(BaseModel):
    confirm: bool
    # From the preview the owner is looking at: exactly these people, this content.
    preview_token: str = Field(min_length=1, max_length=64)
    expected_recipients: int = Field(ge=0)
    send_at: datetime | None = None


@router.post("/broadcasts/{broadcast_id}/schedule")
async def schedule_broadcast(agent_id: UUID, broadcast_id: UUID, body: ScheduleIn,
                             current_user: AdminUser = Depends(require_role(*MANAGERS)),
                             db: AsyncSession = Depends(get_db)):
    """
    The owner's explicit go-ahead for one exact preview. `confirm` must be
    true, `preview_token` must be the latest preview's, and
    `expected_recipients` the number it showed. Customers who qualified since
    are never added; ones who no longer qualify are skipped, with the reason.
    """
    agent = await _require_sales_agent(agent_id, current_user, db)
    if not body.confirm:
        raise HTTPException(status_code=422, detail="Tick the confirmation first.")
    cfg = await _cfg(db, agent.id)
    b = await _locked_broadcast(db, agent.id, broadcast_id)
    now = _now()
    send_at = body.send_at
    if send_at is not None and send_at.tzinfo is None:
        raise HTTPException(status_code=422, detail="Give the time with its time zone.")
    try:
        n = await broadcasts.schedule(db, agent, cfg, b, token=body.preview_token, expected=body.expected_recipients,
                                      send_at=send_at, user_id=await _real_user_id(db, current_user),
                                      user_name=_name(current_user), now=now)
    except broadcasts.BroadcastError as exc:
        raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc)}) from None
    await db.commit()
    logger.info("sales_broadcast_scheduled", agent_id=str(agent.id), broadcast_id=str(b.id), at=b.scheduled_at.isoformat(),
                **n)
    return {**await _broadcast_view(db, b), "scheduled_now": n["scheduled"], "skipped_now": n["skipped"]}


@router.post("/broadcasts/{broadcast_id}/cancel")
async def cancel_broadcast(agent_id: UUID, broadcast_id: UUID,
                           current_user: AdminUser = Depends(require_role(*MANAGERS)), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    b = await _locked_broadcast(db, agent.id, broadcast_id)
    try:
        n = await broadcasts.cancel(db, b, _now())
    except broadcasts.BroadcastError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    await db.commit()
    view = await _broadcast_view(db, b)
    view["withdrawn"] = n
    view["note"] = ("Messages WhatsApp had already accepted cannot be recalled. Everything not yet sent was stopped.")
    return view


# ================================================================ the inbox's view of one chat


@router.get("/conversations/{conversation_id}/automation")
async def conversation_automation(agent_id: UUID, conversation_id: UUID,
                                  current_user: AdminUser = Depends(get_current_user),
                                  db: AsyncSession = Depends(get_db)):
    """Consent, the 24-hour window, follow-ups and broadcasts for one chat, and the templates that can go now."""
    agent = await _require_sales_agent(agent_id, current_user, db)
    conv = (await db.execute(select(SalesConversation).where(
        SalesConversation.id == conversation_id, SalesConversation.agent_id == agent.id))).scalar_one_or_none()
    if conv is None:
        raise HTTPException(status_code=404, detail="No such conversation for this business.")
    contact = await db.get(SalesContact, conv.contact_id)
    now = _now()
    fus = (await db.execute(select(SalesFollowup, SalesFollowupRule.name)
                            .join(SalesFollowupRule, SalesFollowupRule.id == SalesFollowup.rule_id)
                            .where(SalesFollowup.conversation_id == conv.id)
                            .order_by(SalesFollowup.created_at.desc()).limit(50))).all()
    recs = (await db.execute(select(SalesBroadcastRecipient, SalesBroadcast.name)
                             .join(SalesBroadcast, SalesBroadcast.id == SalesBroadcastRecipient.broadcast_id)
                             .where(SalesBroadcastRecipient.conversation_id == conv.id)
                             .order_by(SalesBroadcastRecipient.created_at.desc()).limit(50))).all()
    cat = await templates.catalog(db, agent)
    usable = []
    for r in cat.rows:
        m = cat.mappings.get((r.name, r.language))
        v = _template_view(r, m)
        if v["usable"]:
            usable.append({"id": v["mapping"]["id"], "name": r.name, "language": r.language,
                           "category": r.category, "marketing": templates.is_marketing(r),
                           "allowed": not templates.is_marketing(r) or consent.can_promote(contact)})
    return {
        "consent": _consent_view(contact, await consent.history(db, contact.id)),
        "window_open": window_open(conv.last_inbound_at, now),
        "window_closes_at": (conv.last_inbound_at + SERVICE_WINDOW) if conv.last_inbound_at else None,
        "promotions_paused_at": conv.promotions_paused_at,
        "followups": [{"id": str(f.id), "rule": name, "status": f.status, "due_at": f.due_at, "attempt": f.attempt,
                       "reason": f.reason, "sent_at": f.sent_at, "replied_at": f.replied_at,
                       "reply_match": f.reply_match} for f, name in fus],
        "broadcasts": [{"id": str(r.broadcast_id), "name": name, "status": r.status, "sent_at": r.sent_at,
                        "replied_at": r.replied_at, "reply_match": r.reply_match,
                        "reason": r.reason} for r, name in recs],
        "templates": usable,
    }


@router.post("/conversations/{conversation_id}/promotions/resume")
async def resume_promotions(agent_id: UUID, conversation_id: UUID,
                            current_user: AdminUser = Depends(require_role(*MANAGERS)),
                            db: AsyncSession = Depends(get_db)):
    """A person turns promotions back on for one customer after a takeover. Consent is still required."""
    agent = await _require_sales_agent(agent_id, current_user, db)
    try:
        conv, _ = await inbox.lock_chat(db, agent.id, conversation_id)
    except inbox.InboxError:
        raise HTTPException(status_code=404, detail="No such conversation for this business.") from None
    conv.promotions_paused_at = None
    await db.commit()
    return {"promotions_paused_at": None}


# ================================================================ overview numbers


AUTOMATION_DEFINITIONS = {
    "followups_scheduled": "Follow-ups planned and not yet due or sent, right now.",
    "followups_sent": "Follow-ups WhatsApp accepted in the period.",
    "followups_replied": "Of those, follow-ups a customer's reply was credited to. One reply counts for one message "
                         "only. Exact: the customer answered that very message (WhatsApp tells us). Inferred: it was "
                         "the last thing we had sent, within 7 days.",
    "followups_stopped": "Follow-ups cancelled or skipped in the period, each with its reason (customer replied, "
                         "STOP, takeover, no consent...).",
    "followups_failed": "Follow-ups WhatsApp refused, or whose delivery is uncertain, in the period.",
    "broadcasts_sent": "Broadcast messages WhatsApp accepted in the period.",
    "broadcasts_delivered": "Of those, ones WhatsApp reported as delivered to the phone.",
    "broadcasts_read": "Of those, ones the customer opened (only counted when their read receipts are on).",
    "broadcasts_replied": "Of those, ones a customer's reply was credited to. Counted like follow-up replies: one "
                          "reply, one message; exact and inferred are shown apart.",
    "broadcasts_unsubscribed": "Customers who said STOP or stopped promotions within 7 days of a broadcast. Counted "
                               "once, against the broadcast they answered or the latest one they got.",
}


async def automation_metrics(db, agent_id, since: datetime, until: datetime, scope: scope_mod.DataScope) -> dict:
    who = scope_mod.contacts(agent_id, scope)
    F, R = SalesFollowup, SalesBroadcastRecipient
    scheduled = (await db.execute(select(func.count()).select_from(F).where(
        F.agent_id == agent_id, F.status == "scheduled", F.contact_id.in_(who)))).scalar_one()
    in_period = (F.agent_id == agent_id, F.contact_id.in_(who), F.updated_at >= since, F.updated_at < until)
    by = dict((await db.execute(select(F.status, func.count()).where(*in_period).group_by(F.status))).all())
    sent = (await db.execute(select(func.count()).select_from(F).where(
        F.agent_id == agent_id, F.contact_id.in_(who), F.sent_at >= since, F.sent_at < until))).scalar_one()
    matched = {k: n for k, n in (await db.execute(select(F.reply_match, func.count()).where(
        F.agent_id == agent_id, F.contact_id.in_(who), F.sent_at >= since, F.sent_at < until,
        F.replied_at.is_not(None)).group_by(F.reply_match))).all()}
    replied, exact = sum(matched.values()), matched.get("exact", 0)
    reasons = dict((await db.execute(select(F.reason_code, func.count()).where(
        *in_period, F.status.in_(("cancelled", "skipped"))).group_by(F.reason_code))).all())
    rq = (R.agent_id == agent_id, R.contact_id.in_(who), R.sent_at >= since, R.sent_at < until)
    b_sent = (await db.execute(select(func.count()).select_from(R).where(*rq))).scalar_one()
    b_rows = (await db.execute(select(SalesMessage.status, SalesMessage.delivered_at, SalesMessage.read_at,
                                      R.replied_at, R.reply_match, R.unsubscribed_at)
                               .join(SalesMessage, SalesMessage.id == R.message_id).where(*rq))).all()
    delivered = sum(1 for s, d, _, _, _, _ in b_rows if d is not None or s in ("delivered", "read"))
    read = sum(1 for s, _, rd, _, _, _ in b_rows if rd is not None or s == "read")
    b_replied = sum(1 for r in b_rows if r[3] is not None)
    b_exact = sum(1 for r in b_rows if r[3] is not None and r[4] == "exact")
    unsub = sum(1 for r in b_rows if r[5] is not None)
    b_count = (await db.execute(select(func.count()).select_from(SalesBroadcast).where(
        SalesBroadcast.agent_id == agent_id, SalesBroadcast.started_at >= since,
        SalesBroadcast.started_at < until))).scalar_one()
    return {
        "followups": {"scheduled_now": scheduled, "sent": sent, "replied": replied,
                      "replied_exact": exact, "replied_inferred": replied - exact,
                      "reply_rate": round(replied / sent, 4) if sent else None,
                      "cancelled": by.get("cancelled", 0), "skipped": by.get("skipped", 0),
                      "failed": by.get("failed", 0) + by.get("uncertain", 0),
                      "stopped_reasons": [{"code": k, "reason": automation.REASONS.get(k, k), "count": v}
                                          for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])]},
        "broadcasts": {"started": b_count, "sent": b_sent, "delivered": delivered, "read": read,
                       "replied": b_replied, "replied_exact": b_exact, "replied_inferred": b_replied - b_exact,
                       "unsubscribed": unsub,
                       "reply_rate": round(b_replied / b_sent, 4) if b_sent else None},
        "definitions": AUTOMATION_DEFINITIONS,
    }
