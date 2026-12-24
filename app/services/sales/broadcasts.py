"""
Sales Assistant, phase 5: broadcasts, one approved template to many customers who agreed.

The problem: Kanchi Silks has a Pongal sale and 400 past customers. Sending
to all 400 would message people who only ever asked one question, people who
said STOP, and people the owner is talking to right now. Each unwanted
message risks a block and a report, and enough of those get the business's
number limited by WhatsApp.

So a broadcast goes only to customers who agreed to offers (consent.py), with
a template Meta approved, after the owner has seen exactly who gets it and
who does not, and why, and confirmed that number. Each customer is checked
again right before their message is queued, and once more by the worker
right before the network call: someone who says STOP at 10:01 does not get
the 10:05 message.

This is a different thing from a campaign (phase 3). A campaign is a link or
QR code customers use to come IN to the chat. A broadcast goes OUT to
customers. Different tables, different screens.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, update

from app.logger import get_logger
from app.models.agent import Agent
from app.models.sales import SalesCampaign, SalesContact, SalesConversation, SalesLead, SalesMessage, SalesSettings
from app.models.sales_automation import SalesBroadcast, SalesBroadcastRecipient, SalesConsentEvent
from app.services.sales import automation, consent, leads, templates
from app.services.sales import scope as scope_mod
from app.services.sales.automation import REASONS
from app.services.sales.config import Condition, SalesConfig, read_config
from app.services.sales.outbound import own_whatsapp

logger = get_logger(__name__)

MAX_AUDIENCE = 5000
MAX_AHEAD = timedelta(days=30)
STALE_CLAIM = timedelta(minutes=5)


class BroadcastError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Person:
    contact: SalesContact
    conversation: SalesConversation | None
    lead: SalesLead | None
    eligible: bool
    code: str = ""
    reason: str = ""
    text: str = ""


def _ids(values) -> list[uuid.UUID]:
    out = []
    for v in values or []:
        try:
            out.append(uuid.UUID(str(v)))
        except ValueError:
            continue
    return out


def clean_audience(aud: dict, cfg: SalesConfig, *, campaign_ids: set[str], offering_ids: set[str]) -> dict:
    """The owner's filters, checked. Raises BroadcastError."""
    data = aud.get("data") or "real"
    if data not in ("real", "test"):
        raise BroadcastError("bad_scope", "Choose real customers or Test chat.")
    stages = list(aud.get("stages") or [])
    for s in stages:
        if cfg.stage(s) is None:
            raise BroadcastError("bad_stage", f"“{s}” is not one of this business's stages.")
    camps = [str(c) for c in aud.get("campaign_ids") or []]
    if any(c not in campaign_ids for c in camps):
        raise BroadcastError("bad_campaign", "One of the chosen campaigns is not this business's.")
    offs = [str(o) for o in aud.get("offering_ids") or []]
    if any(o not in offering_ids for o in offs):
        raise BroadcastError("bad_offering", "One of the chosen offerings is not this business's.")
    fields = []
    keys = {f.key for f in cfg.lead_fields}
    for f in aud.get("fields") or []:
        try:
            cond = Condition.model_validate(f)
        except ValueError:
            raise BroadcastError("bad_field", "One of the detail filters is not set correctly.") from None
        if cond.field not in keys:
            raise BroadcastError("bad_field", f"“{cond.field}” is not one of this business's lead details.")
        fields.append(cond.model_dump(mode="json"))
    return {"data": data, "stages": stages, "campaign_ids": camps, "offering_ids": offs, "fields": fields}


async def audience(db, agent, cfg: SalesConfig, broadcast: SalesBroadcast, now: datetime, *,
                   with_text: int = 0) -> tuple[list[Person], int]:
    """
    Everyone the filters match, each marked eligible or not, with the reason.
    Returns (people, matched). The first `with_text` eligible people get the
    exact text they would receive.
    """
    aud = broadcast.audience or {}
    q = (select(SalesContact, SalesConversation)
         .join(SalesConversation, (SalesConversation.contact_id == SalesContact.id)
               & (SalesConversation.agent_id == SalesContact.agent_id))
         .where(SalesContact.agent_id == agent.id,
                SalesContact.id.in_(scope_mod.contacts(agent.id, aud.get("data") or "real")))
         .order_by(SalesContact.last_seen_at.desc()).limit(MAX_AUDIENCE))
    rows = (await db.execute(q)).all()
    lead_ids = [c.lead_id for _, c in rows if c.lead_id]
    lead_map = {}
    if lead_ids:
        lead_map = {ld.id: ld for ld in (await db.execute(select(SalesLead).where(
            SalesLead.id.in_(lead_ids)))).scalars().all()}
    stages = set(aud.get("stages") or [])
    camp_ids = set(_ids(aud.get("campaign_ids")))
    offering_ids = {str(o) for o in aud.get("offering_ids") or []}
    conds = [Condition.model_validate(f) for f in aud.get("fields") or []]
    mapping = await templates.get_mapping(db, agent.id, broadcast.template_id) if broadcast.template_id else None
    meta = await templates.meta_row(db, agent, mapping.name, mapping.language) if mapping else None
    camps = {}
    people: list[Person] = []
    texts = 0
    for contact, conv in rows:
        lead = lead_map.get(conv.lead_id) if conv.lead_id else None
        if stages and (lead is None or lead.stage not in stages):
            continue
        if camp_ids and not ((lead and (lead.current_campaign_id in camp_ids or lead.first_campaign_id in camp_ids))
                             or contact.acquisition_campaign_id in camp_ids):
            continue
        if offering_ids and not (lead and offering_ids & {str(o) for o in lead.offering_ids or []}):
            continue
        if conds and not (lead and all(leads.condition_holds(c, lead, cfg) for c in conds)):
            continue
        code = _why_not(contact, conv)
        if not code and await automation.sent_today(db, conv.id, now) >= cfg.automation.daily_limit:
            code = "daily_limit"
        text = ""
        if not code and mapping is not None and meta is not None:
            cid = (lead.current_campaign_id or lead.first_campaign_id) if lead else None
            if cid and cid not in camps:
                camps[cid] = await db.get(SalesCampaign, cid)
            try:
                filled = templates.fill(meta, mapping, templates.Context(cfg=cfg, contact=contact, lead=lead,
                                                                         campaign=camps.get(cid)),
                                        overrides=broadcast.variables or None)
                if texts < with_text:
                    text, texts = filled.text, texts + 1
            except templates.TemplateError as exc:
                people.append(Person(contact, conv, lead, False, "template_unusable", str(exc)))
                continue
        people.append(Person(contact, conv, lead, not code, code, REASONS.get(code, "") if code else "", text))
    return people, len(people)


def _why_not(contact: SalesContact, conv: SalesConversation | None) -> str:
    if conv is None:
        return "no_chat"
    if contact.opted_out_at is not None:
        return "opted_out"
    if not consent.can_promote(contact):
        return "no_marketing_consent"
    if conv.promotions_paused_at is not None:
        return "promotions_paused"
    if conv.mode == "human":
        return "owner_took_over"
    return ""


async def template_check(db, agent, broadcast: SalesBroadcast):
    if not broadcast.template_id:
        raise BroadcastError("no_template", "Choose an approved template first. A broadcast can only use one.")
    mapping = await templates.get_mapping(db, agent.id, broadcast.template_id)
    if mapping is None:
        raise BroadcastError("no_template", "That template is no longer set up for this business.")
    meta = await templates.meta_row(db, agent, mapping.name, mapping.language)
    issues = templates.problems(meta, mapping)
    if issues:
        raise BroadcastError(issues[0][0], issues[0][1])
    lost = templates.missing_slots(templates.parse(meta), {**(mapping.variables or {}),
                                                           **(broadcast.variables or {})})
    if lost:
        raise BroadcastError("unmapped", "Choose a value for " + ", ".join(lost) + " first.")
    return mapping, meta


async def schedule(db, agent, cfg: SalesConfig, broadcast: SalesBroadcast, *, expected: int, send_at: datetime | None,
                   user_id, user_name: str, now: datetime) -> int:
    """
    The owner's confirmation. Only works if the number they saw is still the
    number that would get it: if anyone opted out or in since the preview,
    the owner sees the new number first.
    """
    if broadcast.status != "draft":
        raise BroadcastError("not_draft", f"This broadcast is already {broadcast.status}.")
    await template_check(db, agent, broadcast)
    people, _ = await audience(db, agent, cfg, broadcast, now)
    eligible = [p for p in people if p.eligible]
    if not eligible:
        raise BroadcastError("nobody", "Nobody in this audience can receive it. See who is left out and why.")
    if expected != len(eligible):
        raise BroadcastError("count_changed", f"The audience changed since the preview: it is now {len(eligible)}, "
                                              f"not {expected}. Look at the preview again, then confirm.")
    when = send_at or now
    if when > now + MAX_AHEAD:
        raise BroadcastError("too_far", "Schedule it within the next 30 days.")
    if (broadcast.audience or {}).get("data") == "test" and not all(scope_mod.is_test_contact(p.contact)
                                                                     for p in eligible):
        raise BroadcastError("scope", "A Test chat broadcast can only go to Test chat customers.")
    for p in eligible:
        db.add(SalesBroadcastRecipient(broadcast_id=broadcast.id, agent_id=agent.id, contact_id=p.contact.id,
                                       conversation_id=p.conversation.id, status="pending", created_at=now,
                                       updated_at=now))
    broadcast.status = "scheduled"
    broadcast.scheduled_at = max(when, now)
    broadcast.confirmed_by = user_id
    broadcast.confirmed_by_name = user_name[:255]
    broadcast.confirmed_at = now
    broadcast.confirmed_recipients = len(eligible)
    broadcast.per_minute = min(broadcast.per_minute or cfg.automation.broadcast_per_minute, 600)
    return len(eligible)


async def cancel(db, broadcast: SalesBroadcast, now: datetime) -> int:
    if broadcast.status in ("completed", "cancelled"):
        raise BroadcastError("finished", f"This broadcast is already {broadcast.status}.")
    broadcast.status = "cancelled"
    broadcast.cancelled_at = now
    return await automation.cancel_recipients(db, code="broadcast_cancelled", now=now, broadcast_id=broadcast.id)


# ---------------------------------------------------------------- sending, a few a minute


async def dispatch(session_factory, *, now: datetime, redis=None) -> Counter:
    stats: Counter = Counter()
    async with session_factory() as db:
        started = (await db.execute(update(SalesBroadcast).where(
            SalesBroadcast.status == "scheduled", SalesBroadcast.scheduled_at <= now).values(
            status="sending", started_at=now, updated_at=now).returning(SalesBroadcast.id))).scalars().all()
        stats["started"] = len(started)
        await db.commit()
        sending = (await db.execute(select(SalesBroadcast.id).where(SalesBroadcast.status == "sending"))).scalars().all()
    rung = set()
    for bid in sending:
        try:
            await _one_broadcast(session_factory, bid, now, stats, rung)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sales_broadcast_dispatch_failed", broadcast_id=str(bid), error=str(exc))
            stats["error"] += 1
    from app.services.sales.followups import _ring

    await _ring(redis, rung)
    return stats


async def _one_broadcast(session_factory, bid, now: datetime, stats: Counter, rung: set) -> None:
    token = uuid.uuid4()
    async with session_factory() as db:
        b = await db.get(SalesBroadcast, bid)
        row = await db.get(SalesSettings, b.agent_id)
        cfg = read_config(row.config if row else None)
        await db.execute(update(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.broadcast_id == bid, SalesBroadcastRecipient.status == "claimed",
            SalesBroadcastRecipient.message_id.is_(None), SalesBroadcastRecipient.claimed_at < now - STALE_CLAIM)
            .values(status="pending", claim_token=None, claimed_at=None, updated_at=now))
        left = (await db.execute(select(func.count()).select_from(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.broadcast_id == bid,
            SalesBroadcastRecipient.status.in_(("pending", "claimed"))))).scalar_one()
        if left == 0:
            b.status, b.completed_at, b.updated_at = "completed", now, now
            await db.commit()
            stats["completed"] += 1
            return
        if automation.quiet_until(now, cfg.automation.quiet_start, cfg.automation.quiet_end,
                                  automation.zone(cfg)) is not None:
            await db.commit()
            stats["quiet_hours"] += 1
            return
        # The speed limit holds even if two scheduler runs overlap: count what
        # was claimed in the last minute, and only take the rest.
        recent = (await db.execute(select(func.count()).select_from(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.broadcast_id == bid,
            SalesBroadcastRecipient.claimed_at > now - timedelta(seconds=60)))).scalar_one()
        room = max(0, (b.per_minute or 30) - recent)
        ids = []
        if room:
            pick = (select(SalesBroadcastRecipient.id).where(
                SalesBroadcastRecipient.broadcast_id == bid, SalesBroadcastRecipient.status == "pending")
                .order_by(SalesBroadcastRecipient.created_at, SalesBroadcastRecipient.id).limit(room)
                .with_for_update(skip_locked=True))
            ids = (await db.execute(update(SalesBroadcastRecipient).where(
                SalesBroadcastRecipient.id.in_(pick.scalar_subquery())).values(
                status="claimed", claim_token=token, claimed_at=now, updated_at=now)
                .returning(SalesBroadcastRecipient.id))).scalars().all()
        await db.commit()
    for rid in ids:
        outcome, conv_id = await _one_recipient(session_factory, rid, token, now)
        stats[outcome] += 1
        if outcome == "queued":
            rung.add(conv_id)


async def _one_recipient(session_factory, rid, token, now: datetime) -> tuple[str, object]:
    async with session_factory() as db:
        conv_id = (await db.execute(select(SalesBroadcastRecipient.conversation_id).where(
            SalesBroadcastRecipient.id == rid))).scalar_one()
        conv = (await db.execute(select(SalesConversation).where(SalesConversation.id == conv_id)
                                 .with_for_update(of=SalesConversation))).scalar_one_or_none()
        r = (await db.execute(select(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.id == rid, SalesBroadcastRecipient.claim_token == token,
            SalesBroadcastRecipient.status == "claimed").with_for_update())).scalar_one_or_none()
        if r is None:
            await db.rollback()
            return "lost_claim", conv_id
        b = await db.get(SalesBroadcast, r.broadcast_id)
        contact = await db.get(SalesContact, r.contact_id)
        agent = (await db.execute(select(Agent).where(Agent.id == r.agent_id))).scalar_one()
        row = await db.get(SalesSettings, r.agent_id)
        cfg = read_config(row.config if row else None)
        code = "broadcast_cancelled" if b.status == "cancelled" else _why_not(contact, conv)
        if not code and not automation._simulated(conv, contact) and not own_whatsapp(agent).ready:
            code = "not_connected"
        if not code and await automation.sent_today(db, conv.id, now) >= cfg.automation.daily_limit:
            code = "daily_limit"
        decision = None
        if not code:
            lead = await db.get(SalesLead, conv.lead_id) if conv.lead_id else None
            cid = (lead.current_campaign_id or lead.first_campaign_id) if lead else None
            campaign = await db.get(SalesCampaign, cid) if cid else None
            decision = await automation.content_for(
                db, agent, cfg, conversation=conv, contact=contact, lead=lead, campaign=campaign,
                saved_message_id=None, template_id=b.template_id, overrides=b.variables or None, now=now,
                template_only=True)
            if decision.action != "send":
                code = decision.code
        if code:
            r.status = "cancelled" if code == "broadcast_cancelled" else "skipped"
            r.reason_code = code
            r.reason = decision.reason if decision is not None and decision.code == code else REASONS.get(code, code)
            r.updated_at = now
            await db.commit()
            return r.status, conv_id
        decision.record["marketing"] = True
        r.message_id = await automation.queue(
            db, conversation=conv, decision=decision, dedupe_key=f"broadcast:{b.id}",
            automation={"kind": "broadcast", "id": str(r.id), "broadcast_id": str(b.id), "broadcast": b.name,
                        "purpose": "marketing"}, now=now)
        r.updated_at = now
        await db.commit()
        return "queued", conv_id


# ---------------------------------------------------------------- what happened


async def stats(db, broadcast: SalesBroadcast) -> dict:
    """
    Every number on the broadcast's page, from per-recipient rows.

      recipients    customers confirmed by the owner
      sent          WhatsApp accepted the message (includes delivered and read)
      delivered     WhatsApp reported it reached the phone
      read          the customer opened it (only if their read receipts are on)
      replied       the customer wrote back within 7 days of it
      failed        WhatsApp refused it
      uncertain     it may or may not have arrived; never resent
      skipped       left out at sending time, with the reason
      unsubscribed  said STOP or stopped promotions within 7 days of it
    """
    rows = (await db.execute(
        select(SalesBroadcastRecipient.status, SalesBroadcastRecipient.reason_code, SalesBroadcastRecipient.contact_id,
               SalesBroadcastRecipient.sent_at, SalesBroadcastRecipient.replied_at, SalesMessage.status,
               SalesMessage.delivered_at, SalesMessage.read_at)
        .outerjoin(SalesMessage, SalesMessage.id == SalesBroadcastRecipient.message_id)
        .where(SalesBroadcastRecipient.broadcast_id == broadcast.id))).all()
    by = Counter(r[0] for r in rows)
    skipped = Counter(r[1] for r in rows if r[0] == "skipped")
    delivered = sum(1 for r in rows if r[0] == "sent" and (r[6] is not None or r[5] in ("delivered", "read")))
    read = sum(1 for r in rows if r[0] == "sent" and (r[7] is not None or r[5] == "read"))
    replied = sum(1 for r in rows if r[4] is not None)
    sent_at = {r[2]: r[3] for r in rows if r[3] is not None}
    unsub = 0
    if sent_at:
        evs = (await db.execute(select(SalesConsentEvent.contact_id, SalesConsentEvent.at).where(
            SalesConsentEvent.contact_id.in_(list(sent_at)), SalesConsentEvent.status == "revoked"))).all()
        unsub = len({c for c, at in evs if sent_at[c] <= at <= sent_at[c] + timedelta(days=7)})
    return {
        "recipients": len(rows), "pending": by.get("pending", 0) + by.get("claimed", 0), "sent": by.get("sent", 0),
        "delivered": delivered, "read": read, "replied": replied, "failed": by.get("failed", 0),
        "uncertain": by.get("uncertain", 0), "skipped": by.get("skipped", 0), "cancelled": by.get("cancelled", 0),
        "unsubscribed": unsub, "skipped_reasons": {k: v for k, v in skipped.items()},
    }


def reason_words(code: str) -> str:
    return {"no_chat": "Has no chat with this business."}.get(code) or REASONS.get(code, code)


async def has_queued_messages(db, broadcast_id) -> int:
    return (await db.execute(select(func.count()).select_from(SalesMessage).where(
        SalesMessage.dedupe_key == f"broadcast:{broadcast_id}", SalesMessage.status == "queued"))).scalar_one()

