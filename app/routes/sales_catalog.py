"""
Voice Agent Platform — Sales Assistant routes, phase 2: what the business
sells, what it has said, and the messages it wrote.

    GET/POST          /api/v1/agents/{id}/sales/offerings
    PATCH/DELETE      /api/v1/agents/{id}/sales/offerings/{oid}
    POST              /api/v1/agents/{id}/sales/offerings/import      CSV, all or nothing
    GET/POST          /api/v1/agents/{id}/sales/knowledge
    PATCH/DELETE      /api/v1/agents/{id}/sales/knowledge/{kid}
    GET/POST          /api/v1/agents/{id}/sales/offers
    PATCH/DELETE      /api/v1/agents/{id}/sales/offers/{fid}
    GET/POST          /api/v1/agents/{id}/sales/media             upload: JPEG, PNG, PDF
    GET               /api/v1/agents/{id}/sales/media/{mid}/file  signed-in only
    DELETE            /api/v1/agents/{id}/sales/media/{mid}
    GET/POST          /api/v1/agents/{id}/sales/saved-messages
    PATCH/DELETE      /api/v1/agents/{id}/sales/saved-messages/{sid}
    GET               /api/v1/agents/{id}/sales/saved-messages/{sid}/preview

Every route checks the agent belongs to the signed-in account and is a sales
agent (_require_sales_agent), and every query is filtered by its id. An id
from another business gives 404, exactly like an id that does not exist.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user
from app.models.admin_user import AdminUser
from app.models.sales import (
    SalesKnowledge,
    SalesMedia,
    SalesOffer,
    SalesOffering,
    SalesSavedMessage,
    SalesSettings,
)
from app.routes.sales import _require_sales_agent
from app.schemas.sales import (
    ImportResult,
    KnowledgeIn,
    KnowledgeView,
    MediaView,
    OfferIn,
    OfferingIn,
    OfferingView,
    OfferView,
    SavedMessagePreview,
    SavedMessageView,
)
from app.services.sales import catalog, storage
from app.services.sales.config import read_config
from app.services.sales.pricing import OfferRule
from app.services.sales.saved_messages import (
    SavedMessageIn,
    assign_button_ids,
    build_wire,
    check_references,
    media_of,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/api/v1/agents/{agent_id}/sales", tags=["Sales Assistant"])


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _one(db, model, agent_id, row_id):
    row = (
        await db.execute(select(model).where(model.id == row_id, model.agent_id == agent_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Not found")
    return row


async def _cfg(db, agent_id):
    row = await db.get(SalesSettings, agent_id)
    return read_config(row.config if row else None)


# ================================================================ offerings


def _check_attributes(cfg, attributes: dict) -> dict:
    defs = {a.key: a for a in cfg.offering_attributes}
    clean = {}
    for key, value in (attributes or {}).items():
        d = defs.get(key)
        if d is None:
            raise HTTPException(status_code=422, detail=f"'{key}' is not one of this business's item attributes. "
                                                        "Add it in Sales settings first.")
        if d.type == "choice" and value not in d.options:
            raise HTTPException(status_code=422, detail=f"'{d.label}' must be one of: {', '.join(d.options)}.")
        clean[key] = value
    return clean


async def _offering_views(db, agent_id, rows) -> list[OfferingView]:
    offers = await catalog.live_offers(db, agent_id)
    now = _now()
    counts = dict(
        (
            await db.execute(
                select(SalesMedia.offering_id, func.count()).where(SalesMedia.agent_id == agent_id,
                                                                   SalesMedia.offering_id.is_not(None))
                .group_by(SalesMedia.offering_id)
            )
        ).all()
    )
    out = []
    for o in rows:
        q = catalog.quote_for(o, offers, now)
        out.append(OfferingView(
            id=o.id, kind=o.kind, code=o.code, name=o.name, description=o.description, category=o.category,
            price=o.price, currency=o.currency, price_unit=o.price_unit, stock_qty=o.stock_qty,
            is_available=o.is_available, attributes=o.attributes or {}, link=o.link, is_active=o.is_active,
            photo_count=counts.get(o.id, 0), final_price=q.final, offer_name=q.offer_name,
            updated_at=o.updated_at,
        ))
    return out


@router.get("/offerings", response_model=list[OfferingView])
async def list_offerings(agent_id: UUID, q: str | None = None, limit: int = 200,
                         current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    stmt = select(SalesOffering).where(SalesOffering.agent_id == agent.id)
    if q:
        stmt = stmt.where(SalesOffering.search_text.ilike(f"%{q.strip()[:100]}%"))
    rows = (await db.execute(stmt.order_by(SalesOffering.name).limit(max(1, min(limit, 1000))))).scalars().all()
    return await _offering_views(db, agent.id, rows)


def _apply_offering(o: SalesOffering, payload: OfferingIn, cfg) -> None:
    data = payload.model_dump()
    data["kind"] = (data.get("kind") or cfg.offering_kinds[0])[:40]
    data["attributes"] = _check_attributes(cfg, data.get("attributes") or {})
    data["currency"] = data["currency"].upper()
    data["code"] = (data.get("code") or "").strip() or None
    for k, v in data.items():
        setattr(o, k, v)
    o.search_text = catalog.offering_search_text(o)
    o.updated_at = _now()


async def _commit_unique(db, what: str):
    from sqlalchemy.exc import IntegrityError

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"Another {what} already uses that code or name.") from None


@router.post("/offerings", response_model=OfferingView, status_code=201)
async def create_offering(agent_id: UUID, payload: OfferingIn,
                          current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    o = SalesOffering(id=uuid.uuid4(), agent_id=agent.id, created_at=_now())
    _apply_offering(o, payload, await _cfg(db, agent.id))
    db.add(o)
    await _commit_unique(db, "item")
    await db.refresh(o)
    return (await _offering_views(db, agent.id, [o]))[0]


@router.patch("/offerings/{offering_id}", response_model=OfferingView)
async def update_offering(agent_id: UUID, offering_id: UUID, payload: OfferingIn,
                          current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    o = await _one(db, SalesOffering, agent.id, offering_id)
    _apply_offering(o, payload, await _cfg(db, agent.id))
    await _commit_unique(db, "item")
    await db.refresh(o)
    return (await _offering_views(db, agent.id, [o]))[0]


@router.delete("/offerings/{offering_id}", status_code=204)
async def delete_offering(agent_id: UUID, offering_id: UUID,
                          current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    o = await _one(db, SalesOffering, agent.id, offering_id)
    await db.delete(o)
    await db.commit()
    return Response(status_code=204)


@router.post("/offerings/import", response_model=ImportResult)
async def import_offerings(agent_id: UUID, file: UploadFile = File(...), dry_run: bool = Form(False),
                           current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    data = await file.read(catalog.CSV_MAX_BYTES + 1)
    report = await catalog.import_offerings_csv(db, agent.id, await _cfg(db, agent.id), data, dry_run=dry_run)
    if report.saved:
        await _commit_unique(db, "item")
        logger.info("sales_offerings_imported", agent_id=str(agent.id), created=report.created,
                    updated=report.updated)
    else:
        await db.rollback()
    return ImportResult(created=report.created, updated=report.updated, saved=report.saved,
                        errors=report.errors[:200], unknown_columns=report.unknown_columns)


# ================================================================ knowledge


def _kview(k: SalesKnowledge) -> KnowledgeView:
    return KnowledgeView(id=k.id, kind=k.kind, title=k.title, body=k.body, is_active=k.is_active,
                         updated_at=k.updated_at)


@router.get("/knowledge", response_model=list[KnowledgeView])
async def list_knowledge(agent_id: UUID, current_user: AdminUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    rows = (await db.execute(select(SalesKnowledge).where(SalesKnowledge.agent_id == agent.id)
                             .order_by(SalesKnowledge.kind, SalesKnowledge.title))).scalars().all()
    return [_kview(k) for k in rows]


@router.post("/knowledge", response_model=KnowledgeView, status_code=201)
async def create_knowledge(agent_id: UUID, payload: KnowledgeIn, current_user: AdminUser = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    k = SalesKnowledge(id=uuid.uuid4(), agent_id=agent.id, created_at=_now(), updated_at=_now(),
                       **payload.model_dump())
    k.search_text = catalog.knowledge_search_text(k)
    db.add(k)
    await db.commit()
    await db.refresh(k)
    return _kview(k)


@router.patch("/knowledge/{knowledge_id}", response_model=KnowledgeView)
async def update_knowledge(agent_id: UUID, knowledge_id: UUID, payload: KnowledgeIn,
                           current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    k = await _one(db, SalesKnowledge, agent.id, knowledge_id)
    for key, v in payload.model_dump().items():
        setattr(k, key, v)
    k.search_text = catalog.knowledge_search_text(k)
    k.updated_at = _now()
    await db.commit()
    await db.refresh(k)
    return _kview(k)


@router.delete("/knowledge/{knowledge_id}", status_code=204)
async def delete_knowledge(agent_id: UUID, knowledge_id: UUID, current_user: AdminUser = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    await db.delete(await _one(db, SalesKnowledge, agent.id, knowledge_id))
    await db.commit()
    return Response(status_code=204)


# ================================================================ offers


def _fview(f: SalesOffer) -> OfferView:
    rule = OfferRule(str(f.id), f.name, f.discount_type, f.value, f.applies_to or {}, f.starts_at, f.ends_at,
                     f.is_active)
    return OfferView(id=f.id, name=f.name, discount_type=f.discount_type, value=f.value,
                     applies_to=f.applies_to or {}, starts_at=f.starts_at, ends_at=f.ends_at,
                     is_active=f.is_active, campaign_only=f.campaign_only, live_now=rule.live(_now()),
                     updated_at=f.updated_at)


def _check_offer(payload: OfferIn) -> None:
    if payload.discount_type == "percent" and payload.value > 100:
        raise HTTPException(status_code=422, detail="A percentage discount cannot be more than 100.")
    if payload.starts_at and payload.ends_at and payload.ends_at <= payload.starts_at:
        raise HTTPException(status_code=422, detail="The offer must end after it starts.")
    allowed = {"all", "offering_ids", "categories", "kinds"}
    if set(payload.applies_to) - allowed or not payload.applies_to:
        raise HTTPException(status_code=422, detail="Say what the offer applies to: all, offering_ids, "
                                                    "categories or kinds.")


@router.get("/offers", response_model=list[OfferView])
async def list_offers(agent_id: UUID, current_user: AdminUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    rows = (await db.execute(select(SalesOffer).where(SalesOffer.agent_id == agent.id)
                             .order_by(SalesOffer.name))).scalars().all()
    return [_fview(f) for f in rows]


@router.post("/offers", response_model=OfferView, status_code=201)
async def create_offer(agent_id: UUID, payload: OfferIn, current_user: AdminUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    _check_offer(payload)
    f = SalesOffer(id=uuid.uuid4(), agent_id=agent.id, created_at=_now(), updated_at=_now(), **payload.model_dump())
    db.add(f)
    await db.commit()
    await db.refresh(f)
    return _fview(f)


@router.patch("/offers/{offer_id}", response_model=OfferView)
async def update_offer(agent_id: UUID, offer_id: UUID, payload: OfferIn,
                       current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    _check_offer(payload)
    f = await _one(db, SalesOffer, agent.id, offer_id)
    for key, v in payload.model_dump().items():
        setattr(f, key, v)
    f.updated_at = _now()
    await db.commit()
    await db.refresh(f)
    return _fview(f)


@router.delete("/offers/{offer_id}", status_code=204)
async def delete_offer(agent_id: UUID, offer_id: UUID, current_user: AdminUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    await db.delete(await _one(db, SalesOffer, agent.id, offer_id))
    await db.commit()
    return Response(status_code=204)


# ================================================================ media


def _mview(m: SalesMedia) -> MediaView:
    return MediaView(id=m.id, kind=m.kind, filename=m.filename, mime_type=m.mime_type, size_bytes=m.size_bytes,
                     offering_id=m.offering_id, created_at=m.created_at)


@router.get("/media", response_model=list[MediaView])
async def list_media(agent_id: UUID, current_user: AdminUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    rows = (await db.execute(select(SalesMedia).where(SalesMedia.agent_id == agent.id)
                             .order_by(SalesMedia.created_at.desc()))).scalars().all()
    return [_mview(m) for m in rows]


@router.post("/media", response_model=MediaView, status_code=201)
async def upload_media(agent_id: UUID, file: UploadFile = File(...), offering_id: str | None = Form(None),
                       current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    ok, why = storage.uploads_allowed()
    if not ok:
        raise HTTPException(status_code=503, detail=why)
    data = await file.read(storage.UPLOAD_MAX_BYTES + 1)
    try:
        kind = storage.check_upload(data)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    offering_uuid = None
    if offering_id:
        try:
            offering_uuid = (await _one(db, SalesOffering, agent.id, UUID(offering_id))).id
        except ValueError:
            raise HTTPException(status_code=404, detail="Not found") from None
    media_id = uuid.uuid4()
    key = storage.key_for(agent.id, media_id, kind.extension)
    try:
        await storage.get_storage().put(key, data, kind.mime_type)
    except Exception as exc:  # noqa: BLE001 — storage down; say so instead of a bare 500
        logger.error("sales_media_store_failed", agent_id=str(agent.id), error=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The file could not be stored. Try again.") from None
    # A safe display name: no path parts, quotes or control characters.
    name = "".join(ch for ch in (file.filename or "") if ch.isprintable() and ch not in '"/\\')[:200].strip()
    name = name or f"file.{kind.extension}"
    if not name.lower().endswith("." + kind.extension):
        name = f"{name.rsplit('.', 1)[0]}.{kind.extension}"
    m = SalesMedia(id=media_id, agent_id=agent.id, offering_id=offering_uuid, kind=kind.kind, filename=name,
                   mime_type=kind.mime_type, size_bytes=len(data), sha256=storage.sha256(data),
                   storage_key=key, created_at=_now())
    db.add(m)
    try:
        await db.commit()
    except Exception:
        # The row was not saved, so nothing points at the file: remove it.
        await storage.get_storage().delete(key)
        raise
    await db.refresh(m)
    logger.info("sales_media_uploaded", agent_id=str(agent.id), kind=m.kind, size=m.size_bytes)
    return _mview(m)


def _inline(filename: str) -> str:
    """
    The header that names a file. Headers may only hold plain English letters,
    so a photo called "பட்டு.jpg" made the download fail. The real name goes in
    `filename*`, percent-encoded, which every browser reads; the first name is
    the fallback.
    """
    plain = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename)
    return f"inline; filename=\"{plain}\"; filename*=UTF-8''{quote(filename, safe='')}"


@router.get("/media/{media_id}/file")
async def media_file(agent_id: UUID, media_id: UUID, current_user: AdminUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    m = await _one(db, SalesMedia, agent.id, media_id)
    try:
        data = await storage.get_storage().get(m.storage_key)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="The file is missing from storage.") from None
    return Response(content=data, media_type=m.mime_type, headers={
        "Content-Disposition": _inline(m.filename),
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
    })


@router.delete("/media/{media_id}", status_code=204)
async def delete_media(agent_id: UUID, media_id: UUID, current_user: AdminUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    m = await _one(db, SalesMedia, agent.id, media_id)
    key = m.storage_key
    await db.delete(m)
    await db.commit()
    try:
        await storage.get_storage().delete(key)
    except Exception as exc:  # noqa: BLE001 — the row is gone; a leftover file is harmless
        logger.warning("sales_media_file_delete_failed", error=str(exc))
    return Response(status_code=204)


# ================================================================ saved messages


def _sview(s: SalesSavedMessage) -> SavedMessageView:
    return SavedMessageView(id=s.id, name=s.name, body=s.body, media_id=s.media_id, link_url=s.link_url,
                            buttons=s.buttons or [], updated_at=s.updated_at)


@router.get("/saved-messages", response_model=list[SavedMessageView])
async def list_saved(agent_id: UUID, current_user: AdminUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    rows = (await db.execute(select(SalesSavedMessage).where(SalesSavedMessage.agent_id == agent.id)
                             .order_by(SalesSavedMessage.name))).scalars().all()
    return [_sview(s) for s in rows]


async def _save_saved(db, agent_id, row: SalesSavedMessage, payload: SavedMessageIn) -> None:
    try:
        await check_references(db, agent_id, payload, self_id=row.id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    row.name = payload.name
    row.body = payload.body
    row.media_id = UUID(payload.media_id) if payload.media_id else None
    row.link_url = payload.link_url
    row.buttons = assign_button_ids(payload.buttons, row.buttons)
    row.updated_at = _now()


@router.post("/saved-messages", response_model=SavedMessageView, status_code=201)
async def create_saved(agent_id: UUID, payload: SavedMessageIn, current_user: AdminUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    row = SalesSavedMessage(id=uuid.uuid4(), agent_id=agent.id, created_at=_now(), buttons=[])
    await _save_saved(db, agent.id, row, payload)
    db.add(row)
    await _commit_unique(db, "saved message")
    await db.refresh(row)
    return _sview(row)


@router.patch("/saved-messages/{saved_id}", response_model=SavedMessageView)
async def update_saved(agent_id: UUID, saved_id: UUID, payload: SavedMessageIn,
                       current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    row = await _one(db, SalesSavedMessage, agent.id, saved_id)
    await _save_saved(db, agent.id, row, payload)
    await _commit_unique(db, "saved message")
    await db.refresh(row)
    return _sview(row)


@router.delete("/saved-messages/{saved_id}", status_code=204)
async def delete_saved(agent_id: UUID, saved_id: UUID, current_user: AdminUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    row = await _one(db, SalesSavedMessage, agent.id, saved_id)
    cfg = await _cfg(db, agent.id)
    if cfg.welcome_saved_message_id == str(row.id):
        raise HTTPException(status_code=409, detail="This is the welcome message. Choose another welcome "
                                                    "in Sales settings first.")
    from app.models.sales import SalesCampaign

    used_by = (await db.execute(select(SalesCampaign.name).where(
        SalesCampaign.agent_id == agent.id, SalesCampaign.welcome_saved_message_id == row.id,
        SalesCampaign.archived_at.is_(None)))).scalars().first()
    if used_by:
        raise HTTPException(status_code=409, detail=f"The campaign “{used_by}” greets customers with this "
                                                    "message. Choose another welcome for it first.")
    await db.delete(row)
    await db.commit()
    return Response(status_code=204)


@router.get("/saved-messages/{saved_id}/preview", response_model=SavedMessagePreview)
async def preview_saved(agent_id: UUID, saved_id: UUID, customer_name: str | None = "Priya",
                        current_user: AdminUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    agent = await _require_sales_agent(agent_id, current_user, db)
    row = await _one(db, SalesSavedMessage, agent.id, saved_id)
    media = await media_of(db, agent.id, row.media_id) if row.media_id else None
    cfg = await _cfg(db, agent.id)
    wire, kind, record = build_wire(row, media, business_name=cfg.business.name, customer_name=customer_name)
    text = (wire.get("text") or {}).get("body") or ((wire.get("interactive") or {}).get("body") or {}).get("text") \
        or (wire.get(kind) or {}).get("caption")
    return SavedMessagePreview(kind=kind, text=text, buttons=record.get("buttons") or [],
                               media=record.get("media"), wire=wire)
