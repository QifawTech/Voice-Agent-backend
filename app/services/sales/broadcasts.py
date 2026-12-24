"""
Sales Assistant, phase 5: broadcasts, one approved template to many customers who agreed.

The problem: Kanchi Silks has a Pongal sale and 400 past customers. Sending
to all 400 would message people who only ever asked one question, people who
said STOP, and people the owner is talking to right now. Each unwanted
message risks a block and a report, and enough of those get the business's
number limited by WhatsApp.

So a broadcast goes only to customers who agreed to offers (consent.py), with
a template Meta approved, after the owner has seen exactly who gets it and
who does not, and why, and confirmed it.

What "confirmed" means (phase 6). The same number is not the same people: if
one customer says STOP and another says yes, 400 is still 400. So the preview
is remembered: the exact list of people, and a fingerprint of the template,
what fills its blanks, and the settings. The owner's confirmation names that
preview. From then on:

  - nobody is ever added. Someone who agrees to offers a minute later waits
    for the next broadcast;
  - someone who no longer qualifies (STOP, a takeover, a lead that moved on)
    is skipped, with the reason;
  - if the template, its values or the business details it prints change,
    nothing more is sent. The owner confirmed different words.

Each customer is checked again right before their message is queued, and once
more by the worker right before the network call: someone who says STOP at
10:01 does not get the 10:05 message.

This is a different thing from a campaign (phase 3). A campaign is a link or
QR code customers use to come IN to the chat. A broadcast goes OUT to
customers. Different tables, different screens.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import undefer

from app.logger import get_logger
from app.models.agent import Agent
from app.models.sales import SalesCampaign, SalesContact, SalesConversation, SalesLead, SalesMessage, SalesSettings
from app.models.sales_automation import SalesBroadcast, SalesBroadcastRecipient
from app.services.sales import automation, consent, leads, templates
from app.services.sales import scope as scope_mod
from app.services.sales.automation import REASONS, Decision, _no
from app.services.sales.config import Condition, SalesConfig, read_config
from app.services.sales.outbound import own_whatsapp

logger = get_logger(__name__)

MAX_AUDIENCE = 5000
SCAN_PAGE = 1000
PREVIEW_LASTS = timedelta(hours=24)  # an older preview must be looked at again
MAX_AHEAD = timedelta(days=30)
STALE_CLAIM = timedelta(minutes=5)
REASONS.setdefault("no_chat", "Has no chat with this business.")
REASONS.setdefault("internal_error", "Something went wrong on our side, so nothing was sent to this customer.")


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


def matches(aud: dict, cfg: SalesConfig, contact: SalesContact, lead: SalesLead | None) -> bool:
    """Whether one customer is in the audience the owner described."""
    stages = set(aud.get("stages") or [])
    if stages and (lead is None or lead.stage not in stages):
        return False
    camps = set(_ids(aud.get("campaign_ids")))
    if camps and not ((lead and (lead.current_campaign_id in camps or lead.first_campaign_id in camps))
                      or contact.acquisition_campaign_id in camps):
        return False
    offerings = {str(o) for o in aud.get("offering_ids") or []}
    if offerings and not (lead and offerings & {str(o) for o in lead.offering_ids or []}):
        return False
    conds = [Condition.model_validate(f) for f in aud.get("fields") or []]
    return not conds or bool(lead and all(leads.condition_holds(c, lead, cfg) for c in conds))


async def audience(db, agent, cfg: SalesConfig, broadcast: SalesBroadcast, now: datetime, *,
                   with_text: int = 0, only: list[uuid.UUID] | None = None) -> list[Person]:
    """
    Everyone the filters match, each marked eligible or not, with the reason.
    The first `with_text` eligible people get the exact text they would
    receive. `only`: just these customers (the ones the owner confirmed), and
    one who no longer matches the filters is marked "audience_changed".
    """
    aud = broadcast.audience or {}
    base = (select(SalesContact, SalesConversation, SalesLead)
            .join(SalesConversation, (SalesConversation.contact_id == SalesContact.id)
                  & (SalesConversation.agent_id == SalesContact.agent_id))
            .outerjoin(SalesLead, SalesLead.id == SalesConversation.lead_id)
            .where(SalesContact.agent_id == agent.id,
                   SalesContact.id.in_(scope_mod.contacts(agent.id, aud.get("data") or "real"))))
    if only is not None:
        base = base.where(SalesContact.id.in_(only))
    mapping = await templates.get_mapping(db, agent.id, broadcast.template_id) if broadcast.template_id else None
    meta = await templates.meta_row(db, agent, mapping.name, mapping.language) if mapping else None
    busy = await automation.sent_today_many(db, agent.id, now)
    camps: dict = {}
    people: list[Person] = []
    texts, last = 0, None
    while True:
        # Read in pages, filter, and count only those who match. Reading the
        # first 5,000 customers and then filtering would silently miss people.
        page = base if last is None else base.where(SalesContact.id > last)
        rows = (await db.execute(page.order_by(SalesContact.id).limit(SCAN_PAGE))).all()
        for contact, conv, lead in rows:
            match = matches(aud, cfg, contact, lead)
            if not match and only is None:
                continue
            code = _why_not(contact, conv) or ("" if match else "audience_changed")
            if not code and busy.get(conv.id, 0) >= cfg.automation.daily_limit:
                code = "daily_limit"
            text = ""
            if not code and mapping is not None and meta is not None:
                cid = (lead.current_campaign_id or lead.first_campaign_id) if lead else None
                if cid and cid not in camps:
                    camps[cid] = await db.get(SalesCampaign, cid)
                if templates.uses_campaign(mapping, broadcast.variables) and \
                        automation.campaign_over(camps.get(cid), now):
                    people.append(Person(contact, conv, lead, False, "campaign_ended", REASONS["campaign_ended"]))
                    continue
                try:
                    filled = templates.fill(meta, mapping, templates.Context(
                        cfg=cfg, contact=contact, lead=lead, campaign=camps.get(cid)),
                        overrides=broadcast.variables or None)
                    if texts < with_text:
                        text, texts = filled.text, texts + 1
                except templates.TemplateError as exc:
                    people.append(Person(contact, conv, lead, False, "template_unusable", str(exc)))
                    continue
            people.append(Person(contact, conv, lead, not code, code, REASONS.get(code, "") if code else "", text))
        if only is None and len(people) > MAX_AUDIENCE:
            raise BroadcastError("too_many", f"This audience has more than {MAX_AUDIENCE:,} customers. Choose a "
                                             "stage, campaign or offering to narrow it, and send in parts.")
        if len(rows) < SCAN_PAGE:
            return people
        last = rows[-1][0].id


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


# ---------------------------------------------------------------- the preview, and confirming it


def _token(broadcast: SalesBroadcast, cfg: SalesConfig, content: str, contact_ids: list[str]) -> str:
    """One code for the whole preview: these people, this content, these limits."""
    a = cfg.automation
    what = [str(broadcast.id), content, broadcast.audience or {}, broadcast.per_minute,
            [a.timezone, a.quiet_start, a.quiet_end, a.daily_limit], sorted(contact_ids)]
    return hashlib.sha256(json.dumps(what, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


async def preview(db, agent, cfg: SalesConfig, broadcast: SalesBroadcast, now: datetime, *,
                  with_text: int = 20) -> tuple[list[Person], str | None, BroadcastError | None]:
    """
    Who gets it and who does not, now. For a draft, remembers it, so that a
    confirmation can point at exactly this. Returns (people, token, problem);
    no token when there is a problem with the template: it cannot be confirmed.
    """
    people = await audience(db, agent, cfg, broadcast, now, with_text=with_text)
    try:
        mapping, meta = await template_check(db, agent, broadcast)
    except BroadcastError as exc:
        if broadcast.status == "draft":
            broadcast.preview = None
        return people, None, exc
    ids = sorted(str(p.contact.id) for p in people if p.eligible)
    content = templates.fingerprint(meta, mapping, cfg, broadcast.variables)
    token = _token(broadcast, cfg, content, ids)
    if broadcast.status == "draft":
        broadcast.preview = {"token": token, "at": now.isoformat(), "content": content, "contact_ids": ids}
    return people, token, None


async def schedule(db, agent, cfg: SalesConfig, broadcast: SalesBroadcast, *, token: str, expected: int,
                   send_at: datetime | None, user_id, user_name: str, now: datetime) -> dict:
    """
    The owner's confirmation of one exact preview. The caller holds the
    broadcast's row lock and has loaded its preview (for_update).

    Refused if that is not the preview last shown, or if the template or the
    settings have changed since. People are not looked up again to fill the
    list: whoever was previewed and still qualifies is scheduled, whoever does
    not is recorded as skipped, and nobody new is added.
    Returns {"scheduled": n, "skipped": n}.
    """
    if broadcast.status != "draft":
        raise BroadcastError("not_draft", f"This broadcast is already {broadcast.status}.")
    mapping, meta = await template_check(db, agent, broadcast)
    shown = broadcast.preview or {}
    if not shown or not token or shown.get("token") != token:
        raise BroadcastError("preview_changed", "This is not the latest preview of this broadcast. Look at who "
                                                "gets it again, then confirm.")
    if datetime.fromisoformat(shown["at"]) < now - PREVIEW_LASTS:
        raise BroadcastError("preview_old", "This preview is more than a day old. Look at who gets it again, "
                                            "then confirm.")
    content = templates.fingerprint(meta, mapping, cfg, broadcast.variables)
    ids = list(shown.get("contact_ids") or [])
    if content != shown.get("content") or _token(broadcast, cfg, content, ids) != token:
        raise BroadcastError("content_changed", "The template or the settings changed since the preview. Look at "
                                                "it again, then confirm.")
    if expected != len(ids):
        raise BroadcastError("count_changed", f"The preview was for {len(ids)} customers, not {expected}. Look at "
                                              "the preview again, then confirm.")
    if not ids:
        raise BroadcastError("nobody", "Nobody in this audience can receive it. See who is left out and why.")
    when = send_at or now
    if when > now + MAX_AHEAD:
        raise BroadcastError("too_far", "Schedule it within the next 30 days.")
    people = await audience(db, agent, cfg, broadcast, now, only=_ids(ids))
    if (broadcast.audience or {}).get("data") == "test" and not all(scope_mod.is_test_contact(p.contact)
                                                                     for p in people):
        raise BroadcastError("scope", "A Test chat broadcast can only go to Test chat customers.")

    def going(p: Person) -> bool:
        # Today's limit may be free again by the time it goes; that is checked then.
        return p.eligible or p.code == "daily_limit"

    scheduled = sum(1 for p in people if going(p))
    if not scheduled:
        raise BroadcastError("nobody", "None of the customers in the preview can receive it any more. Look at the "
                                       "preview again to see why.")
    for p in people:
        ok = going(p)
        db.add(SalesBroadcastRecipient(
            broadcast_id=broadcast.id, agent_id=agent.id, contact_id=p.contact.id, conversation_id=p.conversation.id,
            status="pending" if ok else "skipped", reason_code="" if ok else p.code, reason="" if ok else p.reason,
            created_at=now, updated_at=now))
    broadcast.status = "scheduled"
    broadcast.scheduled_at = max(when, now)
    broadcast.confirmed_by = user_id
    broadcast.confirmed_by_name = user_name[:255]
    broadcast.confirmed_at = now
    broadcast.confirmed_recipients = len(ids)
    broadcast.confirmed_content = content
    broadcast.confirmed_snapshot = {
        "token": token, "template": {"name": meta.name, "language": meta.language, "category": meta.category,
                                     "meta_id": meta.meta_template_id, "body": meta.body},
        "variables": {**(mapping.variables or {}), **(broadcast.variables or {})},
        "audience": broadcast.audience or {}, "per_minute": broadcast.per_minute}
    broadcast.per_minute = min(broadcast.per_minute or cfg.automation.broadcast_per_minute, 600)
    broadcast.preview = None  # the recipients are rows now
    return {"scheduled": scheduled, "skipped": len(people) - scheduled}


async def for_update(db, broadcast_id, agent_id) -> SalesBroadcast | None:
    """
    One broadcast, locked, with its preview. Two clicks on "confirm" are
    handled one after the other, so the second finds it already scheduled.
    """
    return (await db.execute(select(SalesBroadcast).options(undefer(SalesBroadcast.preview)).where(
        SalesBroadcast.id == broadcast_id, SalesBroadcast.agent_id == agent_id).with_for_update()
        .execution_options(populate_existing=True))).scalar_one_or_none()


# ---------------------------------------------------------------- still right?


async def why_stop(db, recipient_id, conv: SalesConversation, contact: SalesContact, lead: SalesLead | None, agent,
                   cfg: SalesConfig, now: datetime) -> Decision | None:
    """
    Should this customer still get this broadcast? Asked when their message is
    queued, and again by the worker right before the network call.
    """
    r = await db.get(SalesBroadcastRecipient, recipient_id)
    b = await db.get(SalesBroadcast, r.broadcast_id) if r is not None else None
    if b is None or b.status == "cancelled":
        return _no("cancel", "broadcast_cancelled")
    if not agent.is_active or agent.deleted_at is not None:
        return _no("skip", "business_inactive")
    code = _why_not(contact, conv)
    if not code and not matches(b.audience or {}, cfg, contact, lead):
        code = "audience_changed"
    if not code and not automation._simulated(conv, contact) and not own_whatsapp(agent).ready:
        code = "not_connected"
    return _no("skip", code) if code else None


async def _content_problem(db, agent, cfg: SalesConfig, b: SalesBroadcast) -> Decision | None:
    """Why nobody can get this broadcast now: the template is not what the owner confirmed."""
    if not agent.is_active or agent.deleted_at is not None:
        return _no("skip", "business_inactive")
    try:
        mapping, meta = await template_check(db, agent, b)
    except BroadcastError as exc:
        return _no("skip", "template_unusable", str(exc))
    if templates.fingerprint(meta, mapping, cfg, b.variables) != b.confirmed_content:
        return _no("skip", "content_changed")
    return None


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
        agent = (await db.execute(select(Agent).where(Agent.id == b.agent_id))).scalar_one()
        await db.execute(update(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.broadcast_id == bid, SalesBroadcastRecipient.status == "claimed",
            SalesBroadcastRecipient.message_id.is_(None), SalesBroadcastRecipient.claimed_at < now - STALE_CLAIM)
            .values(status="pending", claim_token=None, claimed_at=None, updated_at=now))
        problem = await _content_problem(db, agent, cfg, b)
        if problem is not None:
            # Not what the owner confirmed any more: stop here, and say why on
            # everyone who was still waiting.
            res = await db.execute(update(SalesBroadcastRecipient).where(
                SalesBroadcastRecipient.broadcast_id == bid, SalesBroadcastRecipient.status == "pending")
                .values(status="skipped", reason_code=problem.code, reason=problem.reason, updated_at=now))
            stats["skipped"] += res.rowcount or 0
        left = (await db.execute(select(func.count()).select_from(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.broadcast_id == bid,
            SalesBroadcastRecipient.status.in_(("pending", "claimed"))))).scalar_one()
        if left == 0:
            # Only from "sending": a cancel that came in meanwhile stays a cancel.
            res = await db.execute(update(SalesBroadcast).where(
                SalesBroadcast.id == bid, SalesBroadcast.status == "sending").values(
                status="completed", completed_at=now, updated_at=now))
            await db.commit()
            stats["completed"] += res.rowcount or 0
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
        try:
            outcome, conv_id = await _one_recipient(session_factory, rid, token, now)
        except Exception as exc:  # noqa: BLE001 — one customer's bad row must not hold up the rest
            logger.exception("sales_broadcast_recipient_failed", recipient_id=str(rid), error=str(exc))
            stats["error"] += 1
            await _give_up(session_factory, rid, token, now)
            continue
        stats[outcome] += 1
        if outcome == "queued":
            rung.add(conv_id)


async def _give_up(session_factory, rid, token, now: datetime) -> None:
    """
    Nothing was queued for this customer, and trying again would fail the same
    way every five minutes, with everyone claimed after them waiting. Say so.
    """
    async with session_factory() as db:
        await db.execute(update(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.id == rid, SalesBroadcastRecipient.claim_token == token,
            SalesBroadcastRecipient.status == "claimed", SalesBroadcastRecipient.message_id.is_(None)).values(
            status="failed", reason_code="internal_error", reason=REASONS["internal_error"], updated_at=now))
        await db.commit()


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
        lead = await db.get(SalesLead, conv.lead_id) if conv.lead_id else None
        decision = await why_stop(db, r.id, conv, contact, lead, agent, cfg, now)
        if decision is None and await automation.sent_today(db, conv.id, now) >= cfg.automation.daily_limit:
            decision = _no("skip", "daily_limit")
        if decision is None:
            cid = (lead.current_campaign_id or lead.first_campaign_id) if lead else None
            campaign = await db.get(SalesCampaign, cid) if cid else None
            decision = await automation.content_for(
                db, agent, cfg, conversation=conv, contact=contact, lead=lead, campaign=campaign,
                saved_message_id=None, template_id=b.template_id, overrides=b.variables or None, now=now,
                template_only=True)
            if decision.action == "send" and decision.record.get("content") != b.confirmed_content:
                decision = _no("skip", "content_changed")
        if decision.action != "send":
            r.status = "cancelled" if decision.code == "broadcast_cancelled" else "skipped"
            r.reason_code, r.reason, r.updated_at = decision.code[:30], decision.reason, now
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
      replied       customers whose reply was credited to this broadcast:
        replied_exact     they answered this very message (WhatsApp says so)
        replied_inferred  it was the last thing we had sent them, within 7 days
      failed        WhatsApp refused it, or later could not deliver it
      uncertain     it may or may not have arrived; never resent
      skipped       left out at sending time, with the reason
      unsubscribed  said STOP or stopped promotions within 7 days of it, and it
                    was the broadcast they named or the latest they had got
    """
    R = SalesBroadcastRecipient
    rows = (await db.execute(
        select(R.status, R.reason_code, R.replied_at, R.reply_match, R.unsubscribed_at, SalesMessage.status,
               SalesMessage.delivered_at, SalesMessage.read_at)
        .outerjoin(SalesMessage, SalesMessage.id == R.message_id)
        .where(R.broadcast_id == broadcast.id))).all()
    by = Counter(r[0] for r in rows)
    skipped = Counter(r[1] for r in rows if r[0] == "skipped")
    sent = [r for r in rows if r[0] == "sent"]
    replied = [r for r in rows if r[2] is not None]
    exact = sum(1 for r in replied if r[3] == "exact")
    return {
        "recipients": len(rows), "pending": by.get("pending", 0) + by.get("claimed", 0), "sent": len(sent),
        "delivered": sum(1 for r in sent if r[6] is not None or r[5] in ("delivered", "read")),
        "read": sum(1 for r in sent if r[7] is not None or r[5] == "read"),
        "replied": len(replied), "replied_exact": exact, "replied_inferred": len(replied) - exact,
        "failed": by.get("failed", 0), "uncertain": by.get("uncertain", 0), "skipped": by.get("skipped", 0),
        "cancelled": by.get("cancelled", 0), "unsubscribed": sum(1 for r in rows if r[4] is not None),
        "skipped_reasons": [{"code": k, "reason": reason_words(k), "count": v} for k, v in skipped.most_common()],
    }


def reason_words(code: str) -> str:
    return REASONS.get(code, code)


async def has_queued_messages(db, broadcast_id) -> int:
    return (await db.execute(select(func.count()).select_from(SalesMessage).where(
        SalesMessage.dedupe_key == f"broadcast:{broadcast_id}", SalesMessage.status == "queued"))).scalar_one()

