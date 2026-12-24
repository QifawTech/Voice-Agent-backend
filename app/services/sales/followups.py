"""
Sales Assistant, phase 5: follow-up rules the owner sets up, and the clock that runs them.

The problem: a customer who asks and goes quiet is the most common lost sale.
Priya asks about a saree and does not reply to the price. Karthik books a
site visit for Saturday and nobody reminds him. Lakshmi asks for a
quotation, gets it, and hears nothing for a week. A busy owner cannot
remember every one.

A rule says, in the owner's own terms: "If THIS happens, wait THIS long, then
send THIS." Five kinds of "this happens", none tied to an industry:

    no_reply          we wrote last, and the customer has not answered
    stage_stuck       the lead has sat in one of these stages too long
    callback_due      a date the customer asked us to get back to them on
    date_approaching  a date coming up (a visit, a class, an appointment)
    offer_expiring    the campaign the customer came from is about to end

The scheduler process (python -m app.scheduler) runs this every minute, in
three steps, each safe to run twice:

  1. plan     write down each follow-up that should happen, with a key that
              names exactly what it is about, so the same follow-up can never
              be written twice (a unique key in the database)
  2. sweep    cancel planned follow-ups that are already pointless
  3. dispatch claim the ones that are due, check everything again under the
              chat's lock (automation.py), and queue the message for the
              sales worker, which sends it

Why "claim" and not just "send": two scheduler runs can overlap (a slow
minute, a restart). Claiming flips a row from "scheduled" to "claimed" in one
database statement, so only one run gets each row. That stops two runs from
queueing the same follow-up. It does NOT promise WhatsApp receives it
exactly once: if the worker dies after WhatsApp accepted the message but
before writing that down, we cannot know. Such a message is marked
"uncertain" and never resent automatically.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import date, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.logger import get_logger
from app.models.agent import Agent
from app.models.sales import (
    SalesCampaign,
    SalesContact,
    SalesConversation,
    SalesLead,
    SalesOffer,
    SalesSettings,
)
from app.models.sales_automation import FOLLOWUP_TRIGGERS, SalesFollowup, SalesFollowupRule
from app.services.sales import automation, consent
from app.services.sales.automation import REASONS, Decision, _no
from app.services.sales.config import SalesConfig, read_config
from app.services.sales.outbound import own_whatsapp

logger = get_logger(__name__)

STALE_CLAIM = timedelta(minutes=5)
TOO_LATE = timedelta(hours=6)  # a date-based follow-up more than this late is not planned
REASONS.setdefault("attempts_exceeded", "The rule now allows fewer attempts.")

TRIGGER_WORDS = {
    "no_reply": "The customer has not replied",
    "stage_stuck": "The lead has stayed in a stage",
    "callback_due": "A date the customer asked to be contacted on",
    "date_approaching": "A date is coming up",
    "offer_expiring": "The customer's campaign is about to end",
}


class RuleError(ValueError):
    pass


# ---------------------------------------------------------------- checking a rule the owner wrote


def validate_rule(data: dict, cfg: SalesConfig, *, saved_ids: set[str], templates: dict[str, str],
                  campaign_ids: set[str]) -> dict:
    """
    One rule, cleaned. `templates` maps this business's template ids to Meta's
    category. Raises RuleError with one plain sentence.
    """
    out = dict(data)
    trigger = out.get("trigger")
    if trigger not in FOLLOWUP_TRIGGERS:
        raise RuleError("Choose what starts this follow-up.")
    name = (out.get("name") or "").strip()
    if not name:
        raise RuleError("Give the rule a name.")
    out["name"] = name[:120]
    delay = int(out.get("delay_minutes") or 0)
    if delay < 0 or delay > 60 * 24 * 60:
        raise RuleError("The wait must be between 0 minutes and 60 days.")
    if trigger in ("no_reply", "stage_stuck") and delay < 30:
        raise RuleError("Wait at least 30 minutes before following up on silence.")
    out["delay_minutes"] = delay
    stages = [s for s in out.get("stages") or []]
    for s in stages:
        if cfg.stage(s) is None:
            raise RuleError(f"“{s}” is not one of this business's stages.")
        if cfg.stage(s).kind != "open":
            raise RuleError(f"“{cfg.stage(s).label}” is a closed stage; follow-ups are only for open leads.")
    if trigger == "stage_stuck" and not stages:
        raise RuleError("Choose the stage (or stages) a lead must be stuck in.")
    out["stages"] = stages
    if trigger in ("callback_due", "date_approaching"):
        field = next((f for f in cfg.lead_fields if f.key == out.get("date_field")), None)
        if field is None or field.type != "date":
            raise RuleError("Choose which date detail of the lead this rule watches.")
    else:
        out["date_field"] = ""
    camps = [str(c) for c in out.get("campaign_ids") or []]
    for c in camps:
        if c not in campaign_ids:
            raise RuleError("One of the chosen campaigns is not this business's.")
    out["campaign_ids"] = camps
    saved = str(out.get("saved_message_id") or "") or None
    tpl = str(out.get("template_id") or "") or None
    if saved and saved not in saved_ids:
        raise RuleError("That saved message is not this business's.")
    if tpl and tpl not in templates:
        raise RuleError("That template is not set up for this business. Set it up under Messages first.")
    if not saved and not tpl:
        raise RuleError("Choose a saved message (for an open chat), an approved template, or both.")
    out["saved_message_id"], out["template_id"] = saved, tpl
    purpose = out.get("purpose") or "service"
    if purpose not in ("service", "marketing"):
        raise RuleError("Say whether this follow-up is about the customer's own enquiry or a promotion.")
    if tpl and templates[tpl] == "MARKETING" and purpose != "marketing":
        raise RuleError("Meta files that template as MARKETING, so this follow-up counts as a promotion. Mark "
                        "it as a promotion: it will then go only to customers who agreed to offers.")
    if trigger == "offer_expiring" and purpose != "marketing":
        raise RuleError("A reminder that an offer is ending is a promotion. Mark it as one.")
    out["purpose"] = purpose
    attempts = int(out.get("max_attempts") or 1)
    if attempts < 1 or attempts > 5:
        raise RuleError("Attempts must be between 1 and 5.")
    if trigger not in ("no_reply", "stage_stuck"):
        attempts = 1  # a date or an ending offer is reminded once
    out["max_attempts"] = attempts
    for k in ("quiet_start", "quiet_end", "at_time"):
        v = out.get(k) or {"quiet_start": cfg.automation.quiet_start, "quiet_end": cfg.automation.quiet_end,
                           "at_time": "10:00"}[k]
        if not _ok_time(v):
            raise RuleError("Times are written as HH:MM, for example 21:00.")
        out[k] = v
    out["enabled"] = bool(out.get("enabled", False))
    out["cancel_on_reply"] = bool(out.get("cancel_on_reply", trigger != "date_approaching"))
    return out


def _ok_time(v: str) -> bool:
    import re

    return bool(re.match(r"^([01]\d|2[0-3]):[0-5]\d$", v or ""))


# ---------------------------------------------------------------- 1. plan


def _key(rule_id, conversation_id, anchor: str, attempt: int) -> str:
    return f"{uuid.UUID(str(rule_id)).hex}:{uuid.UUID(str(conversation_id)).hex}:{anchor}:{attempt}"


def _date_of(lead: SalesLead, key: str) -> date | None:
    v = ((lead.fields or {}).get(key) or {}).get("value")
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


async def _cfg_for(db, cache: dict, agent_id) -> SalesConfig:
    if agent_id not in cache:
        row = await db.get(SalesSettings, agent_id)
        cache[agent_id] = read_config(row.config if row else None)
    return cache[agent_id]


async def plan(db, now: datetime) -> int:
    """Write down every follow-up that should exist. Safe to run any number of times."""
    rules = (await db.execute(select(SalesFollowupRule).join(Agent, Agent.id == SalesFollowupRule.agent_id).where(
        SalesFollowupRule.enabled.is_(True), Agent.is_active.is_(True), Agent.deleted_at.is_(None)))).scalars().all()
    cache: dict = {}
    made = 0
    for rule in rules:
        cfg = await _cfg_for(db, cache, rule.agent_id)
        try:
            made += await _plan_rule(db, rule, cfg, now)
        except Exception as exc:  # noqa: BLE001 — one bad rule must not stop the others
            logger.exception("sales_followup_plan_failed", rule_id=str(rule.id), error=str(exc))
    return made


async def _plan_rule(db, rule: SalesFollowupRule, cfg: SalesConfig, now: datetime) -> int:
    q = (select(SalesLead, SalesConversation, SalesContact)
         .join(SalesConversation, SalesConversation.lead_id == SalesLead.id)
         .join(SalesContact, SalesContact.id == SalesConversation.contact_id)
         .where(SalesLead.agent_id == rule.agent_id, SalesLead.closed_at.is_(None),
                SalesContact.opted_out_at.is_(None), SalesConversation.mode == "ai"))
    if rule.stages:
        q = q.where(SalesLead.stage.in_(rule.stages))
    camp_ids = [uuid.UUID(c) for c in rule.campaign_ids or []]
    if camp_ids:
        q = q.where(or_(SalesLead.current_campaign_id.in_(camp_ids), SalesLead.first_campaign_id.in_(camp_ids)))
    if rule.purpose == "marketing":
        q = q.where(SalesContact.marketing_opt_in_at.is_not(None), SalesConversation.promotions_paused_at.is_(None))
    if rule.trigger == "no_reply":
        q = q.where(SalesConversation.last_inbound_at.is_not(None),
                    SalesConversation.last_outbound_at > SalesConversation.last_inbound_at)
    rows = (await db.execute(q.limit(5000))).all()
    if not rows:
        return 0
    delay = timedelta(minutes=rule.delay_minutes)
    tz = automation.zone(cfg)
    wanted: list[tuple] = []  # (lead, conversation, contact, anchor, base_due)
    if rule.trigger == "offer_expiring":
        camps = (await db.execute(select(SalesCampaign).where(
            SalesCampaign.agent_id == rule.agent_id, SalesCampaign.is_active.is_(True),
            SalesCampaign.archived_at.is_(None), SalesCampaign.ends_at > now))).scalars().all()
        camps = {c.id: c for c in camps if not camp_ids or c.id in camp_ids}
    for lead, conv, contact in rows:
        if rule.trigger == "no_reply":
            wanted.append((lead, conv, contact, f"in:{conv.last_inbound_at.timestamp():.0f}",
                           conv.last_outbound_at + delay))
        elif rule.trigger == "stage_stuck":
            wanted.append((lead, conv, contact, f"stage:{lead.stage}:{lead.stage_changed_at.timestamp():.0f}",
                           lead.stage_changed_at + delay))
        elif rule.trigger in ("callback_due", "date_approaching"):
            day = _date_of(lead, rule.date_field)
            if day is None:
                continue
            base = automation.at_local(day, rule.at_time, tz)
            due = base + delay if rule.trigger == "callback_due" else base - delay
            if due < now - TOO_LATE or (rule.trigger == "date_approaching" and base < now):
                continue
            wanted.append((lead, conv, contact, f"date:{rule.date_field}:{day.isoformat()}", due))
        elif rule.trigger == "offer_expiring":
            camp = camps.get(lead.current_campaign_id) or camps.get(lead.first_campaign_id)
            if camp is None:
                continue
            due = camp.ends_at - delay
            if due < now - TOO_LATE:
                continue
            wanted.append((lead, conv, contact, f"campaign:{camp.id.hex[:12]}:{camp.ends_at.timestamp():.0f}", due))
    if not wanted:
        return 0
    existing = (await db.execute(select(SalesFollowup).where(
        SalesFollowup.rule_id == rule.id,
        SalesFollowup.conversation_id.in_({w[1].id for w in wanted})))).scalars().all()
    latest: dict[tuple, SalesFollowup] = {}
    for fu in existing:
        k = (fu.conversation_id, fu.anchor)
        if k not in latest or fu.attempt > latest[k].attempt:
            latest[k] = fu
    made = 0
    for lead, conv, contact, anchor, base_due in wanted:
        prev = latest.get((conv.id, anchor))
        if prev is None:
            attempt, due = 1, base_due
        elif prev.status == "sent" and prev.attempt < rule.max_attempts and prev.sent_at:
            attempt, due = prev.attempt + 1, prev.sent_at + delay
        else:
            continue
        res = await db.execute(pg_insert(SalesFollowup).values(
            id=uuid.uuid4(), agent_id=rule.agent_id, rule_id=rule.id, conversation_id=conv.id, lead_id=lead.id,
            contact_id=contact.id, attempt=attempt, anchor=anchor[:80],
            idempotency_key=_key(rule.id, conv.id, anchor, attempt), due_at=due, status="scheduled",
            created_at=now, updated_at=now).on_conflict_do_nothing(constraint="uq_sales_followups_key")
            .returning(SalesFollowup.id))
        made += res.scalar_one_or_none() is not None
    return made


# ---------------------------------------------------------------- 2. sweep


async def sweep(db, now: datetime) -> int:
    """Cancel planned follow-ups that can no longer be right, so the owner's list is honest."""
    n = 0
    cases = (
        ("rule_disabled", SalesFollowup.rule_id.in_(select(SalesFollowupRule.id).where(
            SalesFollowupRule.enabled.is_(False)))),
        ("lead_won", SalesFollowup.lead_id.in_(select(SalesLead.id).where(SalesLead.stage_kind == "won"))),
        ("lead_lost", SalesFollowup.lead_id.in_(select(SalesLead.id).where(SalesLead.stage_kind == "lost"))),
        ("opted_out", SalesFollowup.contact_id.in_(select(SalesContact.id).where(
            SalesContact.opted_out_at.is_not(None)))),
        ("owner_took_over", SalesFollowup.conversation_id.in_(select(SalesConversation.id).where(
            SalesConversation.mode == "human"))),
    )
    for code, cond in cases:
        res = await db.execute(update(SalesFollowup).where(SalesFollowup.status == "scheduled", cond).values(
            status="cancelled", reason_code=code, reason=REASONS[code], finished_at=now, updated_at=now))
        n += res.rowcount or 0
    return n


# ---------------------------------------------------------------- 3. dispatch


async def dispatch(session_factory, *, now: datetime, limit: int = 100, redis=None) -> Counter:
    stats: Counter = Counter()
    token = uuid.uuid4()
    async with session_factory() as db:
        # A run that claimed rows and then died before queueing them: put
        # them back. Safe, because queueing uses the follow-up's own id as
        # the message's dedupe key, so a second try cannot make a second message.
        res = await db.execute(update(SalesFollowup).where(
            SalesFollowup.status == "claimed", SalesFollowup.message_id.is_(None),
            SalesFollowup.claimed_at < now - STALE_CLAIM).values(status="scheduled", claim_token=None,
                                                                 claimed_at=None, updated_at=now))
        stats["recovered"] = res.rowcount or 0
        due = (select(SalesFollowup.id).where(SalesFollowup.status == "scheduled", SalesFollowup.due_at <= now)
               .order_by(SalesFollowup.due_at).limit(limit).with_for_update(skip_locked=True))
        ids = (await db.execute(update(SalesFollowup).where(SalesFollowup.id.in_(due.scalar_subquery()))
                                .values(status="claimed", claim_token=token, claimed_at=now, updated_at=now)
                                .returning(SalesFollowup.id))).scalars().all()
        await db.commit()
    rung = set()
    for fid in ids:
        try:
            outcome, conv_id = await _dispatch_one(session_factory, fid, token, now)
        except Exception as exc:  # noqa: BLE001 — left claimed; recovered by the next runs
            logger.exception("sales_followup_dispatch_failed", followup_id=str(fid), error=str(exc))
            stats["error"] += 1
            continue
        stats[outcome] += 1
        if outcome == "queued":
            rung.add(conv_id)
    await _ring(redis, rung)
    return stats


async def _ring(redis, conversation_ids) -> None:
    """Wake a sales worker. Only a speed-up: its sweep finds queued messages anyway."""
    if not redis or not conversation_ids:
        return
    from app.services.sales import queue as sales_queue

    for cid in conversation_ids:
        try:
            await sales_queue.push(redis, str(cid))
        except Exception:  # noqa: BLE001
            return


async def _dispatch_one(session_factory, fid, token, now: datetime) -> tuple[str, object]:
    async with session_factory() as db:
        conv_id = (await db.execute(select(SalesFollowup.conversation_id).where(SalesFollowup.id == fid))).scalar_one()
        # The chat first, then the follow-up: the same order as a takeover.
        conv = (await db.execute(select(SalesConversation).where(SalesConversation.id == conv_id)
                                 .with_for_update(of=SalesConversation))).scalar_one()
        fu = (await db.execute(select(SalesFollowup).where(
            SalesFollowup.id == fid, SalesFollowup.claim_token == token, SalesFollowup.status == "claimed")
            .with_for_update())).scalar_one_or_none()
        if fu is None:
            await db.rollback()
            return "lost_claim", conv_id
        rule = await db.get(SalesFollowupRule, fu.rule_id)
        contact = await db.get(SalesContact, fu.contact_id)
        lead = await db.get(SalesLead, fu.lead_id) if fu.lead_id else None
        agent = (await db.execute(select(Agent).where(Agent.id == fu.agent_id))).scalar_one()
        row = await db.get(SalesSettings, fu.agent_id)
        cfg = read_config(row.config if row else None)
        decision = await evaluate(db, fu, rule, conv, contact, lead, agent, cfg, now)
        if decision.action == "send":
            marketing = rule.purpose == "marketing" or bool(decision.record.get("marketing"))
            decision.record["marketing"] = marketing
            fu.message_id = await automation.queue(
                db, conversation=conv, decision=decision, dedupe_key=f"followup:{fu.id}",
                automation={"kind": "followup", "id": str(fu.id), "rule_id": str(rule.id), "rule": rule.name,
                            "purpose": "marketing" if marketing else "service"},
                campaign_id=lead.current_campaign_id if lead else None, now=now)
            fu.kind = decision.kind
            fu.reason_code, fu.reason = "", ""
            outcome = "queued"
        elif decision.action == "defer":
            fu.status, fu.claim_token, fu.claimed_at = "scheduled", None, None
            fu.due_at = decision.defer_until
            fu.reason_code, fu.reason = decision.code, decision.reason
            outcome = "deferred"
        else:
            fu.status = "cancelled" if decision.action == "cancel" else "skipped"
            fu.reason_code, fu.reason = decision.code, decision.reason
            fu.finished_at = now
            outcome = fu.status
        fu.updated_at = now
        await db.commit()
        logger.info("sales_followup_dispatched", followup_id=str(fid), outcome=outcome, code=decision.code)
        return outcome, conv_id


async def evaluate(db, fu: SalesFollowup, rule: SalesFollowupRule | None, conv: SalesConversation,
                   contact: SalesContact, lead: SalesLead | None, agent, cfg: SalesConfig, now: datetime) -> Decision:
    """Every check, in the order a person would ask them. The first that fails decides."""
    if rule is None:
        return _no("cancel", "rule_deleted")
    if not rule.enabled:
        return _no("cancel", "rule_disabled")
    if fu.attempt > rule.max_attempts:
        return _no("cancel", "attempts_exceeded")
    if contact.opted_out_at is not None:
        return _no("cancel", "opted_out")
    if conv.mode == "human":
        return _no("cancel", "owner_took_over")
    if lead is not None and lead.stage_kind == "won":
        return _no("cancel", "lead_won")
    if lead is not None and lead.stage_kind == "lost":
        return _no("cancel", "lead_lost")
    if lead is not None and rule.stages and lead.stage not in rule.stages:
        return _no("cancel", "stage_changed")
    if rule.trigger == "stage_stuck" and lead is not None and not fu.anchor.startswith(f"stage:{lead.stage}:"):
        return _no("cancel", "stage_changed")
    if rule.cancel_on_reply and conv.last_inbound_at and conv.last_inbound_at > fu.created_at:
        return _no("cancel", "customer_replied")
    if rule.trigger == "no_reply" and conv.last_inbound_at and \
            fu.anchor != f"in:{conv.last_inbound_at.timestamp():.0f}":
        return _no("cancel", "customer_replied")
    if rule.trigger in ("callback_due", "date_approaching") and lead is not None:
        day = _date_of(lead, rule.date_field)
        if day is None or fu.anchor != f"date:{rule.date_field}:{day.isoformat()}":
            return Decision("cancel", "superseded", "The date changed, so a new follow-up replaces this one.")
        if rule.trigger == "date_approaching" and automation.at_local(day, rule.at_time, automation.zone(cfg)) < now:
            return _no("skip", "date_passed")
    campaign = None
    camp_id = (lead.current_campaign_id or lead.first_campaign_id) if lead else None
    if camp_id is not None:
        campaign = await db.get(SalesCampaign, camp_id)
    if rule.trigger == "offer_expiring" or rule.campaign_ids:
        ended = _campaign_ended(campaign, now)
        if ended is None and campaign is not None and campaign.offer_ids:
            ended = await _offers_ended(db, campaign, now)
        if ended:
            return Decision("cancel", "campaign_ended", ended)
        if rule.trigger == "offer_expiring" and campaign is not None and \
                fu.anchor != f"campaign:{campaign.id.hex[:12]}:{campaign.ends_at.timestamp():.0f}":
            return Decision("cancel", "superseded", "The campaign's end date changed, so a new follow-up replaces this.")
    marketing = rule.purpose == "marketing" or await automation.is_marketing_template(db, agent, rule.template_id)
    if marketing and not consent.can_promote(contact):
        return _no("skip", "no_marketing_consent")
    if marketing and conv.promotions_paused_at is not None:
        return _no("skip", "promotions_paused")
    simulated = automation._simulated(conv, contact)
    if not simulated and not own_whatsapp(agent).ready:
        return _no("skip", "not_connected")
    quiet = automation.quiet_until(now, rule.quiet_start, rule.quiet_end, automation.zone(cfg))
    if quiet is not None:
        return Decision("defer", "quiet_hours", f"Waiting for quiet hours to end ({rule.quiet_end}).",
                        defer_until=quiet)
    if await automation.sent_today(db, conv.id, now) >= cfg.automation.daily_limit:
        return Decision("defer", "daily_limit", REASONS["daily_limit"] + " Trying again in a few hours.",
                        defer_until=now + timedelta(hours=4))
    return await automation.content_for(db, agent, cfg, conversation=conv, contact=contact, lead=lead,
                                        campaign=campaign, saved_message_id=rule.saved_message_id,
                                        template_id=rule.template_id, overrides=None, now=now)


def _campaign_ended(campaign: SalesCampaign | None, now: datetime) -> str | None:
    if campaign is None:
        return "The campaign this follow-up is about no longer exists."
    if not campaign.is_active or campaign.archived_at is not None:
        return "The campaign was switched off."
    if campaign.ends_at <= now:
        return "The campaign has ended."
    return None


async def _offers_ended(db, campaign: SalesCampaign, now: datetime) -> str | None:
    ids = []
    for i in campaign.offer_ids or []:
        try:
            ids.append(uuid.UUID(str(i)))
        except ValueError:
            continue
    if not ids:
        return None
    offers = (await db.execute(select(SalesOffer).where(SalesOffer.id.in_(ids),
                                                        SalesOffer.agent_id == campaign.agent_id))).scalars().all()
    live = [o for o in offers if o.is_active and (o.ends_at is None or o.ends_at > now)
            and (o.starts_at is None or o.starts_at <= now)]
    return None if live else "The campaign's offer has ended."


# ---------------------------------------------------------------- one entry point for the scheduler


async def run(session_factory, *, now: datetime, redis=None) -> dict:
    """Plan, sweep, dispatch and reconcile. Each step commits on its own."""
    out: dict = {}
    async with session_factory() as db:
        out["planned"] = await plan(db, now)
        await db.commit()
    async with session_factory() as db:
        out["swept"] = await sweep(db, now)
        await db.commit()
    out.update({f"dispatch_{k}": v for k, v in (await dispatch(session_factory, now=now, redis=redis)).items()})
    async with session_factory() as db:
        out["reconciled"] = await automation.reconcile(db, now)
        await db.commit()
    return out
