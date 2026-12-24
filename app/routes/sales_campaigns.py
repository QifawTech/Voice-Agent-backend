"""
Voice Agent Platform — Sales Assistant routes, phase 3: campaigns.

    GET/POST     /api/v1/agents/{id}/sales/campaigns              list (q, state), create
    GET/PATCH    /api/v1/agents/{id}/sales/campaigns/{cid}
    DELETE       /api/v1/agents/{id}/sales/campaigns/{cid}        only if no customer came through it
    POST         /api/v1/agents/{id}/sales/campaigns/{cid}/archive     hide, keep history
    POST         /api/v1/agents/{id}/sales/campaigns/{cid}/restore
    GET          /api/v1/agents/{id}/sales/campaigns/{cid}/link        wa.me link + pre-filled text
    GET          /api/v1/agents/{id}/sales/campaigns/{cid}/qr          QR code, SVG or PNG
    GET          /api/v1/agents/{id}/sales/campaign-analytics          per campaign, with definitions

Same rules as every sales route: the agent must belong to the signed-in
account and be a sales agent, every query is filtered by its id, and an id
from another business is a 404, exactly like one that does not exist. A
campaign can only point at this business's own saved messages, offerings and
offers; anything else is refused when it is saved.
"""

from __future__ import annotations

import io
import uuid
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import and_, distinct, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user
from app.models.admin_user import AdminUser
from app.models.sales import (
    CAMPAIGN_SOURCES,
    SalesAttentionEvent,
    SalesCampaign,
    SalesCampaignTouch,
    SalesConversation,
    SalesMessage,
    SalesOffer,
    SalesOffering,
    SalesSavedMessage,
    SalesSettings,
)
from app.routes.sales import _require_sales_agent
from app.schemas.sales import (
    CampaignAnalytics,
    CampaignIn,
    CampaignLink,
    CampaignStats,
    CampaignView,
)
from app.services.sales import campaigns as cmp
from app.services.sales import scope as scope_mod
from app.services.sales.scope import DataScope
from app.services.sales.config import read_config

logger = get_logger(__name__)
router = APIRouter(prefix="/api/v1/agents/{agent_id}/sales", tags=["Sales Assistant"])


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _cfg(db, agent_id):
    row = await db.get(SalesSettings, agent_id)
    return read_config(row.config if row else None)


async def _campaign(db, agent_id, campaign_id) -> SalesCampaign:
    row = (await db.execute(select(SalesCampaign).where(
        SalesCampaign.id == campaign_id, SalesCampaign.agent_id == agent_id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Not found")
    return row


def _view(c: SalesCampaign, labels: dict, enquiries: int = 0) -> CampaignView:
    return CampaignView(
        id=c.id, name=c.name, description=c.description, code=c.code, objective=c.objective,
        objective_label=labels.get(c.objective, c.objective.replace("_", " ")),
        source=c.source, source_detail=c.source_detail, ad_ids=list(c.ad_ids or []),
        starts_at=c.starts_at, ends_at=c.ends_at, is_active=c.is_active, archived_at=c.archived_at,
        state=cmp.state(c, _now()), prefilled_message=c.prefilled_message, welcome_text=c.welcome_text,
        welcome_saved_message_id=c.welcome_saved_message_id,
        offering_ids=[UUID(str(i)) for i in (c.offering_ids or [])],
        offer_ids=[UUID(str(i)) for i in (c.offer_ids or [])],
        ai_instructions=c.ai_instructions, enquiries=enquiries,
        created_at=c.created_at, updated_at=c.updated_at,
    )


async def _owned_ids(db, model, agent_id, ids: list[UUID], what: str) -> None:
    """Every id must be one of THIS business's rows. One sentence if not."""
    if not ids:
        return
    unique = set(ids)
    found = (await db.execute(select(func.count()).select_from(model).where(
        model.agent_id == agent_id, model.id.in_(unique)))).scalar_one()
    if found != len(unique):
        raise HTTPException(status_code=422, detail=f"One of the chosen {what} does not exist in this business.")


async def _validate(db, agent_id, payload: CampaignIn, cfg, *, campaign_id=None) -> dict:
    try:
        code = cmp.normalise_code(payload.code)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if payload.objective not in cfg.objective_labels():
        raise HTTPException(status_code=422, detail="Choose one of this business's campaign objectives "
                                                    "(Sales settings → Campaign objectives).")
    if payload.source not in CAMPAIGN_SOURCES:
        raise HTTPException(status_code=422, detail=f"Source must be one of: {', '.join(CAMPAIGN_SOURCES)}.")
    starts, ends = payload.starts_at, payload.ends_at
    if starts.tzinfo is None or ends.tzinfo is None:
        raise HTTPException(status_code=422, detail="Give the start and end with a time zone.")
    if ends <= starts:
        raise HTTPException(status_code=422, detail="The campaign must end after it starts.")
    if payload.welcome_saved_message_id:
        await _owned_ids(db, SalesSavedMessage, agent_id, [payload.welcome_saved_message_id], "welcome messages")
    await _owned_ids(db, SalesOffering, agent_id, payload.offering_ids, "items")
    await _owned_ids(db, SalesOffer, agent_id, payload.offer_ids, "offers")

    ad_ids = sorted({a.strip() for a in payload.ad_ids if a and a.strip()})
    if any(len(a) > 100 for a in ad_ids):
        raise HTTPException(status_code=422, detail="An ad id is too long.")
    if ad_ids:
        # One ad must mean one campaign, or a customer's arrival is a guess.
        others = (await db.execute(select(SalesCampaign).where(
            SalesCampaign.agent_id == agent_id,
            SalesCampaign.id != (campaign_id or uuid.uuid4())))).scalars().all()
        for other in others:
            clash = set(ad_ids) & {str(a) for a in (other.ad_ids or [])}
            if clash:
                raise HTTPException(status_code=409, detail=f"The ad id {sorted(clash)[0]} already belongs to "
                                                            f"the campaign “{other.name}”.")

    prefilled = payload.prefilled_message.strip()
    if f"({code})" not in prefilled.upper():
        prefilled = f"{prefilled} ({code})"
    return dict(
        name=payload.name.strip(), description=payload.description.strip(), code=code,
        objective=payload.objective, source=payload.source, source_detail=payload.source_detail.strip(),
        ad_ids=ad_ids, starts_at=starts, ends_at=ends, is_active=payload.is_active,
        prefilled_message=prefilled[:500], welcome_text=payload.welcome_text.strip(),
        welcome_saved_message_id=payload.welcome_saved_message_id,
        offering_ids=[str(i) for i in dict.fromkeys(payload.offering_ids)],
        offer_ids=[str(i) for i in dict.fromkeys(payload.offer_ids)],
        ai_instructions=payload.ai_instructions.strip(),
    )


async def _commit(db):
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Another campaign of this business already uses that code.") \
            from None


async def _enquiry_counts(db, agent_id) -> dict:
    rows = (await db.execute(
        select(SalesCampaignTouch.campaign_id, func.count())
        .where(SalesCampaignTouch.agent_id == agent_id, SalesCampaignTouch.counts_as_enquiry.is_(True))
        .group_by(SalesCampaignTouch.campaign_id))).all()
    return dict(rows)


# ================================================================ CRUD


@router.get("/campaigns", response_model=list[CampaignView])
async def list_campaigns(agent_id: UUID, q: str | None = None, state: str | None = None,
                         include_archived: bool = False,
                         current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    query = select(SalesCampaign).where(SalesCampaign.agent_id == agent.id)
    if q and q.strip():
        like = f"%{q.strip()[:60]}%"
        query = query.where(or_(SalesCampaign.name.ilike(like), SalesCampaign.code.ilike(like),
                                SalesCampaign.description.ilike(like)))
    rows = (await db.execute(query.order_by(SalesCampaign.created_at.desc()))).scalars().all()
    now = _now()
    if state:
        rows = [c for c in rows if cmp.state(c, now) == state]
    elif not include_archived:
        rows = [c for c in rows if c.archived_at is None]
    labels = (await _cfg(db, agent.id)).objective_labels()
    counts = await _enquiry_counts(db, agent.id)
    return [_view(c, labels, counts.get(c.id, 0)) for c in rows]


@router.post("/campaigns", response_model=CampaignView, status_code=201)
async def create_campaign(agent_id: UUID, payload: CampaignIn, current_user: AdminUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    cfg = await _cfg(db, agent.id)
    fields = await _validate(db, agent.id, payload, cfg)
    c = SalesCampaign(id=uuid.uuid4(), agent_id=agent.id, created_at=_now(), updated_at=_now(), **fields)
    db.add(c)
    await _commit(db)
    await db.refresh(c)
    logger.info("sales_campaign_created", agent_id=str(agent.id), campaign_id=str(c.id), code=c.code)
    return _view(c, cfg.objective_labels())


@router.get("/campaigns/{campaign_id}", response_model=CampaignView)
async def get_campaign(agent_id: UUID, campaign_id: UUID, current_user: AdminUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    c = await _campaign(db, agent.id, campaign_id)
    counts = await _enquiry_counts(db, agent.id)
    return _view(c, (await _cfg(db, agent.id)).objective_labels(), counts.get(c.id, 0))


@router.patch("/campaigns/{campaign_id}", response_model=CampaignView)
async def update_campaign(agent_id: UUID, campaign_id: UUID, payload: CampaignIn,
                          current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    c = await _campaign(db, agent.id, campaign_id)
    cfg = await _cfg(db, agent.id)
    fields = await _validate(db, agent.id, payload, cfg, campaign_id=c.id)
    if fields["code"] != c.code:
        used = (await db.execute(select(func.count()).select_from(SalesCampaignTouch).where(
            SalesCampaignTouch.campaign_id == c.id))).scalar_one()
        if used:
            # Posters and ads already printed carry the old code. Changing it
            # would quietly send those customers to the default assistant.
            raise HTTPException(status_code=409, detail="Customers have already used this code, so it cannot "
                                                        "change. Create a new campaign for a new code.")
    for key, value in fields.items():
        setattr(c, key, value)
    c.updated_at = _now()
    await _commit(db)
    await db.refresh(c)
    counts = await _enquiry_counts(db, agent.id)
    return _view(c, cfg.objective_labels(), counts.get(c.id, 0))


@router.post("/campaigns/{campaign_id}/archive", response_model=CampaignView)
async def archive_campaign(agent_id: UUID, campaign_id: UUID, current_user: AdminUser = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    c = await _campaign(db, agent.id, campaign_id)
    c.archived_at = c.archived_at or _now()
    c.updated_at = _now()
    await db.commit()
    await db.refresh(c)
    return _view(c, (await _cfg(db, agent.id)).objective_labels())


@router.post("/campaigns/{campaign_id}/restore", response_model=CampaignView)
async def restore_campaign(agent_id: UUID, campaign_id: UUID, current_user: AdminUser = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    c = await _campaign(db, agent.id, campaign_id)
    c.archived_at = None
    c.updated_at = _now()
    await db.commit()
    await db.refresh(c)
    return _view(c, (await _cfg(db, agent.id)).objective_labels())


@router.delete("/campaigns/{campaign_id}", status_code=204)
async def delete_campaign(agent_id: UUID, campaign_id: UUID, current_user: AdminUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    c = await _campaign(db, agent.id, campaign_id)
    used = (await db.execute(select(func.count()).select_from(SalesCampaignTouch).where(
        SalesCampaignTouch.campaign_id == c.id))).scalar_one()
    if used:
        raise HTTPException(status_code=409, detail="Customers have arrived through this campaign. Archive it "
                                                    "instead, so their history stays true.")
    await db.delete(c)
    await db.commit()
    return Response(status_code=204)


# ================================================================ link and QR


def _link(agent, c: SalesCampaign) -> CampaignLink:
    text = cmp.prefilled_text(c)
    number, reason = cmp.display_number_of(agent)
    if number is None:
        return CampaignLink(ready=False, reason=reason, prefilled_text=text)
    return CampaignLink(ready=True, number=number, prefilled_text=text, url=cmp.whatsapp_link(number, text))


@router.get("/campaigns/{campaign_id}/link", response_model=CampaignLink)
async def campaign_link(agent_id: UUID, campaign_id: UUID, current_user: AdminUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    return _link(agent, await _campaign(db, agent.id, campaign_id))


@router.get("/campaigns/{campaign_id}/qr")
async def campaign_qr(agent_id: UUID, campaign_id: UUID, format: str = Query("svg", pattern="^(svg|png)$"),
                      scale: int = Query(8, ge=2, le=40), download: bool = False,
                      current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """
    The campaign link as a QR code, made on our own server.

    Generated here rather than by a free online QR service: that service would
    see every link and could change or log it.
    """
    import segno

    agent = await _require_sales_agent(agent_id, current_user, db)
    c = await _campaign(db, agent.id, campaign_id)
    link = _link(agent, c)
    if not link.ready:
        raise HTTPException(status_code=409, detail=link.reason)
    qr = segno.make(link.url, error="m", micro=False)
    buf = io.BytesIO()
    if format == "png":
        qr.save(buf, kind="png", scale=scale, border=4)
        media = "image/png"
    else:
        qr.save(buf, kind="svg", scale=scale, border=4, xmldecl=False, svgns=True)
        media = "image/svg+xml"
    headers = {"Cache-Control": "private, no-store"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="campaign-{c.code}.{format}"'
    return Response(content=buf.getvalue(), media_type=media, headers=headers)


# ================================================================ analytics

DEFINITIONS = {
    "enquiries": "Customer messages that started a visit through this campaign: the first message carrying its "
                 "code or ad while the campaign was live, or the first one after a long silence. Opening the link "
                 "or scanning the QR code is not counted; nothing reaches us until the customer sends. Repeats of "
                 "the code in the same visit and redelivered webhooks are not counted.",
    "unique_customers": "Different customers with at least one enquiry through this campaign.",
    "new_customers": "Of those, customers whose very first message to this business was an enquiry through this "
                     "campaign.",
    "returning_customers": "Of those, customers who had written to this business before (directly or through "
                           "another campaign).",
    "engaged_conversations": "Visits through this campaign in which the customer sent at least one more message "
                             "after arriving.",
    "messages_from_customers": "Customer messages received while their chat was in this campaign.",
    "replies_sent": "Replies the business sent (fixed or AI) to those customer messages.",
    "needed_human": "Different chats handed to a person while in this campaign (an AI question it could not "
                    "answer, a request for a human, a broken button).",
    "ignored_arrivals": "Messages carrying the code or ad while the campaign was not live (not started, ended, "
                        "paused or archived). These customers got the default assistant and no campaign offer.",
    "leads": "Leads opened in the period whose visit came through this campaign (the campaign that brought THAT "
             "lead; a customer's first-ever source is kept separately and never changes).",
    "confirmed_conversions": "Of those leads, the ones a person has marked won. The assistant never marks a sale.",
}
NOTE = ("Enquiries are not sales. A conversion counts only when a person marks the lead won. Ad impressions, "
        "link clicks, ad spend and return on spend are not known here and are not shown.")


@router.get("/campaign-analytics", response_model=CampaignAnalytics)
async def campaign_analytics(agent_id: UUID, since: datetime | None = None, until: datetime | None = None,
                             data: DataScope = "real",
                             current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    stats = await compute_analytics(db, agent.id, since=since, until=until, scope=data)
    return CampaignAnalytics(since=since, until=until, definitions=DEFINITIONS, campaigns=stats[0],
                             not_from_campaigns=stats[1], note=NOTE, data=data, data_note=scope_mod.SCOPE_NOTE[data])


def _window(column, since, until):
    conds = []
    if since is not None:
        conds.append(column >= since)
    if until is not None:
        conds.append(column < until)
    return conds


async def compute_analytics(db, agent_id, *, since=None, until=None,
                            scope: "DataScope" = "real") -> tuple[list[CampaignStats], CampaignStats]:
    """Every number on the campaign dashboard, worked out from stored rows only.

    Real customers and Test chat are counted apart, never together (scope.py).
    """
    who = scope_mod.contacts(agent_id, scope)
    chats = scope_mod.conversations(agent_id, scope)
    now = _now()
    campaigns = (await db.execute(select(SalesCampaign).where(SalesCampaign.agent_id == agent_id)
                                  .order_by(SalesCampaign.created_at))).scalars().all()
    T = SalesCampaignTouch
    tw = _window(T.at, since, until)
    base = [T.agent_id == agent_id, T.contact_id.in_(who), *tw]

    enquiry_rows = (await db.execute(
        select(T.campaign_id, func.count(), func.count(distinct(T.contact_id)))
        .where(*base, T.counts_as_enquiry.is_(True)).group_by(T.campaign_id))).all()
    enquiries = {r[0]: (r[1], r[2]) for r in enquiry_rows}

    # New: the customer's acquisition is this campaign and the touch that
    # acquired them is in the window. Returning: an enquiry from anyone else.
    new_rows = (await db.execute(
        select(T.campaign_id, func.count(distinct(T.contact_id)))
        .where(*base, T.counts_as_enquiry.is_(True), T.contact_was_new.is_(True)).group_by(T.campaign_id))).all()
    new = dict(new_rows)

    ignored = dict((await db.execute(
        select(T.campaign_id, func.count()).where(*base, T.campaign_state != cmp.LIVE)
        .group_by(T.campaign_id))).all())

    M = SalesMessage
    mw = _window(M.created_at, since, until)
    inbound = dict((await db.execute(
        select(M.campaign_id, func.count()).where(M.agent_id == agent_id, M.direction == "in",
                                                  M.conversation_id.in_(chats), *mw)
        .group_by(M.campaign_id))).all())
    Reply = M.__table__.alias("reply")
    Inb = M.__table__.alias("inb")
    replies = dict((await db.execute(
        select(Inb.c.campaign_id, func.count(Reply.c.id))
        .select_from(Reply.join(Inb, Reply.c.reply_to_id == Inb.c.id))
        .where(Reply.c.agent_id == agent_id, Reply.c.direction == "out", Reply.c.conversation_id.in_(chats),
               Reply.c.status.in_(("queued", "sending", "sent", "delivered", "read")),
               *(_window(Reply.c.created_at, since, until)))
        .group_by(Inb.c.campaign_id))).all())

    # Engaged: after the arrival message, the same customer wrote again while
    # the chat was still in this campaign.
    Later = M.__table__.alias("later")
    engaged = dict((await db.execute(
        select(T.campaign_id, func.count(distinct(T.id)))
        .select_from(T.__table__.join(Later, and_(Later.c.conversation_id == T.conversation_id,
                                                  Later.c.direction == "in",
                                                  Later.c.campaign_id == T.campaign_id,
                                                  Later.c.id != T.message_id,
                                                  Later.c.created_at > T.at)))
        .where(*base, T.counts_as_enquiry.is_(True)).group_by(T.campaign_id))).all())

    A = SalesAttentionEvent
    human = dict((await db.execute(
        select(A.campaign_id, func.count(distinct(A.conversation_id)))
        .where(A.agent_id == agent_id, A.conversation_id.in_(chats), *(_window(A.at, since, until)))
        .group_by(A.campaign_id))).all())

    from app.models.sales import SalesLead

    L = SalesLead
    lead_rows = (await db.execute(
        select(L.first_campaign_id, func.count(), func.count().filter(L.stage_kind == "won"))
        .where(L.agent_id == agent_id, L.contact_id.in_(who), *(_window(L.created_at, since, until)))
        .group_by(L.first_campaign_id))).all()
    lead_counts = {r[0]: (r[1], r[2]) for r in lead_rows}

    out = []
    for c in campaigns:
        n_enq, n_unique = enquiries.get(c.id, (0, 0))
        n_new = new.get(c.id, 0)
        out.append(CampaignStats(
            campaign_id=c.id, name=c.name, code=c.code, state=cmp.state(c, now), enquiries=n_enq,
            unique_customers=n_unique, new_customers=n_new, returning_customers=max(n_unique - n_new, 0),
            engaged_conversations=engaged.get(c.id, 0), messages_from_customers=inbound.get(c.id, 0),
            replies_sent=replies.get(c.id, 0), needed_human=human.get(c.id, 0),
            ignored_arrivals=ignored.get(c.id, 0), leads=lead_counts.get(c.id, (0, 0))[0],
            confirmed_conversions=lead_counts.get(c.id, (0, 0))[1]))
    direct = CampaignStats(
        campaign_id=None, name="Not from a campaign", code=None, state=None, enquiries=0, unique_customers=0,
        new_customers=0, returning_customers=0, engaged_conversations=0,
        messages_from_customers=inbound.get(None, 0), replies_sent=replies.get(None, 0),
        needed_human=human.get(None, 0), ignored_arrivals=0, leads=lead_counts.get(None, (0, 0))[0],
        confirmed_conversions=lead_counts.get(None, (0, 0))[1])
    return out, direct
