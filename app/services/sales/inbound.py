"""
Sales Assistant — the webhook's quick part: write it down, answer Meta.

The problem: answering takes time, and Meta does not wait
---------------------------------------------------------
From phase 2, replying to Priya means asking the AI, which takes 3 to 20
seconds. Meta expects the webhook to answer at once. If it waits, Meta sends
the same message again, and Priya gets two replies. If we answer Meta first
and do the work in memory, a restart in the middle loses her message.

So the webhook does only the part that must not be lost: it writes each
message into Postgres as `pending` and answers 200. The sales worker does the
slow part afterwards. Postgres is the to-do list, so nothing is lost on a
restart, and Meta's id is unique, so a redelivered message is simply not
written a second time.

This module also records Meta's delivery reports (sent / delivered / read /
failed) against the replies we sent, matched by Meta's id or by our own id,
which every send carries in `biz_opaque_callback_data`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.logger import get_logger
from app.models.sales import (
    INBOUND_IGNORED,
    INBOUND_PENDING,
    OUT_DELIVERED,
    OUT_FAILED,
    OUT_READ,
    OUT_SENT,
    OUT_STATUS_RANK,
    SalesContact,
    SalesConversation,
    SalesMessage,
)

logger = get_logger(__name__)

_MEDIA_KINDS = ("image", "document", "audio", "video", "sticker")
# Kept for the record, never answered: a thumbs-up on our reply is not a
# question.
_SILENT_KINDS = ("reaction",)


@dataclass
class IngestResult:
    conversation_ids: set = field(default_factory=set)
    stored: int = 0
    duplicates: int = 0
    statuses: int = 0


def _utc(ts) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def storable(value):
    """
    The same data without what Postgres cannot hold.

    The problem: Postgres text cannot contain a NUL character or half of an
    emoji. One such message made the save fail, the webhook answered 503, and
    Meta would have sent the same delivery again and again for hours, holding
    up every other message in it.
    """
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")
    if isinstance(value, dict):
        return {storable(k): storable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [storable(v) for v in value]
    return value


def parse_message(message: dict) -> tuple[str, str | None, dict]:
    """
    One Meta message reduced to (kind, text, payload). Never raises.

    The payload keeps only what later steps need: which button was tapped,
    which media id arrived, which ad the customer came from. Media itself is
    not downloaded here; the webhook must stay fast.
    """
    kind = str(message.get("type") or "unsupported")
    payload: dict = {}
    body: str | None = None

    if kind == "text":
        body = (message.get("text") or {}).get("body")
    elif kind == "button":
        # A quick-reply tap on a template we sent. `payload` is what we
        # attached to the button; `text` is what the customer saw.
        button = message.get("button") or {}
        body = button.get("text")
        payload["button_payload"] = button.get("payload")
    elif kind == "interactive":
        interactive = message.get("interactive") or {}
        reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
        body = reply.get("title")
        payload["button_id"] = reply.get("id")
        payload["interactive_type"] = interactive.get("type")
    elif kind in _MEDIA_KINDS:
        media = message.get(kind) or {}
        body = media.get("caption")
        payload.update({
            "media_id": media.get("id"),
            "mime_type": media.get("mime_type"),
            "filename": media.get("filename"),
        })
    elif kind == "location":
        loc = message.get("location") or {}
        payload.update({k: loc.get(k) for k in ("latitude", "longitude", "name", "address")})
    elif kind == "reaction":
        reaction = message.get("reaction") or {}
        payload.update({"emoji": reaction.get("emoji"), "message_id": reaction.get("message_id")})
    elif kind not in ("contacts", "order", "system"):
        kind = "unsupported"

    if message.get("referral"):
        payload["referral"] = message["referral"]
    if message.get("context"):
        payload["context"] = message["context"]
    if body is not None:
        body = str(body)[:4096]
    return kind, body, payload


async def _upsert_contact(db, *, agent_id, wa_id, name, simulated, now) -> uuid.UUID:
    insert = pg_insert(SalesContact).values(
        id=uuid.uuid4(), agent_id=agent_id, wa_id=wa_id, profile_name=name,
        is_simulated=simulated, first_seen_at=now, last_seen_at=now,
        created_at=now, updated_at=now,
    )
    stmt = insert.on_conflict_do_update(
        index_elements=["agent_id", "wa_id"],
        set_={
            # A message without a profile name must not wipe the one we have.
            "profile_name": func.coalesce(insert.excluded.profile_name, SalesContact.profile_name),
            "last_seen_at": func.greatest(SalesContact.last_seen_at, now),
            "updated_at": now,
        },
    ).returning(SalesContact.id)
    return (await db.execute(stmt)).scalar_one()


async def _upsert_conversation(db, *, agent_id, contact_id, phone_number_id, simulated, now) -> uuid.UUID:
    stmt = (
        pg_insert(SalesConversation)
        .values(
            id=uuid.uuid4(), agent_id=agent_id, contact_id=contact_id,
            phone_number_id=phone_number_id, is_simulated=simulated, mode="ai",
            unread_count=0, needs_attention=False, created_at=now, updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["agent_id", "contact_id"])
    )
    await db.execute(stmt)
    return (
        await db.execute(
            select(SalesConversation.id).where(
                SalesConversation.agent_id == agent_id,
                SalesConversation.contact_id == contact_id,
            )
        )
    ).scalar_one()


async def ingest_change(
    db: AsyncSession,
    *,
    agent_id,
    phone_number_id: str,
    value: dict,
    simulated: bool = False,
    now: datetime | None = None,
) -> IngestResult:
    """
    Store every message and delivery report in one change. Does not commit.

    Everything written is scoped to `agent_id`, which the caller has already
    proved owns `phone_number_id` (see routing.py). Nothing in the payload is
    allowed to choose the business.
    """
    now = now or datetime.now(timezone.utc)
    result = IngestResult()
    value = storable(value) if isinstance(value, dict) else {}
    names = {
        str(c.get("wa_id")): (str((c.get("profile") or {}).get("name") or "")[:255] or None)
        for c in value.get("contacts") or []
        if isinstance(c, dict) and c.get("wa_id")
    }

    for message in value.get("messages") or []:
        if not isinstance(message, dict):
            continue
        wa_id = "".join(ch for ch in str(message.get("from") or "") if ch.isalnum() or ch == "-")
        message_id = message.get("id")
        # Too long to be a real WhatsApp number or id: the columns hold 32 and
        # 160, and a value that cannot be saved must not cause endless retries.
        if not wa_id or not message_id or len(wa_id) > 32 or len(str(message_id)) > 160:
            logger.warning("sales_message_without_sender_or_id")
            continue
        if simulated != wa_id.startswith("sim-"):
            # A simulator number must never become a real contact, and a real
            # number must never be marked simulated.
            logger.warning("sales_message_simulation_mismatch")
            continue

        kind, body, payload = parse_message(message)
        status = INBOUND_IGNORED if kind in _SILENT_KINDS else INBOUND_PENDING
        received_at = _utc(message.get("timestamp")) or now

        contact_id = await _upsert_contact(
            db, agent_id=agent_id, wa_id=wa_id, name=names.get(wa_id),
            simulated=simulated, now=now,
        )
        conversation_id = await _upsert_conversation(
            db, agent_id=agent_id, contact_id=contact_id,
            phone_number_id=phone_number_id, simulated=simulated, now=now,
        )

        inserted = (
            await db.execute(
                pg_insert(SalesMessage)
                .values(
                    id=uuid.uuid4(), agent_id=agent_id, conversation_id=conversation_id,
                    direction="in", sender="customer", kind=kind, body=body,
                    payload=payload or None, wa_message_id=str(message_id),
                    status=status, received_at=received_at, attempts=0,
                    created_at=now, updated_at=now,
                    processed_at=now if status == INBOUND_IGNORED else None,
                )
                .on_conflict_do_nothing(index_elements=["wa_message_id"])
                .returning(SalesMessage.id)
            )
        ).scalar_one_or_none()

        if inserted is None:
            result.duplicates += 1
            continue
        result.stored += 1

        values = {
            "last_inbound_at": func.greatest(
                func.coalesce(SalesConversation.last_inbound_at, received_at), received_at
            ),
            "updated_at": now,
        }
        if status == INBOUND_PENDING:
            values["unread_count"] = SalesConversation.unread_count + 1
            result.conversation_ids.add(conversation_id)
        await db.execute(
            update(SalesConversation).where(SalesConversation.id == conversation_id).values(**values)
        )
        if payload.get("referral"):
            # The first ad that brought them is the one that counts.
            await db.execute(
                update(SalesConversation)
                .where(SalesConversation.id == conversation_id, SalesConversation.referral.is_(None))
                .values(referral=payload["referral"])
            )

    for status in value.get("statuses") or []:
        if await apply_status(db, agent_id=agent_id, status=status, now=now):
            result.statuses += 1

    return result


_STATUS_MAP = {"sent": OUT_SENT, "delivered": OUT_DELIVERED, "read": OUT_READ, "failed": OUT_FAILED}


def _rank(status: str) -> int:
    # failed ranks below everything: if Meta later says "delivered", Meta wins.
    return OUT_STATUS_RANK.get(status, -1)


async def apply_status(db: AsyncSession, *, agent_id, status: dict, now: datetime) -> bool:
    """Record one delivery report against our outgoing message. Never raises."""
    new = _STATUS_MAP.get(str(status.get("status") or ""))
    if new is None:
        return False
    wamid = status.get("id")
    our_id = None
    try:
        if status.get("biz_opaque_callback_data"):
            our_id = uuid.UUID(str(status["biz_opaque_callback_data"]))
    except ValueError:
        our_id = None

    matches = []
    if wamid:
        matches.append(SalesMessage.wa_message_id == str(wamid))
    if our_id:
        matches.append(SalesMessage.id == our_id)
    if not matches:
        return False

    row = (
        await db.execute(
            select(SalesMessage)
            .where(SalesMessage.agent_id == agent_id, SalesMessage.direction == "out", or_(*matches))
            .with_for_update()
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return False

    at = _utc(status.get("timestamp")) or now
    if row.wa_message_id is None and wamid:
        row.wa_message_id = str(wamid)

    if new == OUT_FAILED:
        if _rank(row.status) < _rank(OUT_DELIVERED):
            errors = status.get("errors") or [{}]
            first = errors[0] or {}
            row.status = OUT_FAILED
            row.failed_at = at
            row.error_code = str(first.get("code")) if first.get("code") is not None else row.error_code
            row.error = (first.get("title") or first.get("message") or "WhatsApp could not deliver it.")[:500]
    elif _rank(new) > _rank(row.status):
        row.status = new
        if new == OUT_SENT and row.sent_at is None:
            row.sent_at = at
        if new == OUT_DELIVERED:
            row.delivered_at = at
        if new == OUT_READ:
            row.read_at = at
    row.updated_at = now
    automation_ref = (row.payload or {}).get("automation")
    if automation_ref:
        # A follow-up or broadcast message: its own row must tell the same
        # story ("sent" that WhatsApp later could not deliver, or "uncertain"
        # that turns out to have arrived).
        from app.services.sales import automation

        await db.flush()
        await automation.sync_from_message(db, automation_ref, row.id, row.status, now, code=row.error_code,
                                           reason=row.error)
    return True
