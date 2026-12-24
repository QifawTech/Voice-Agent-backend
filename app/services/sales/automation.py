"""
Sales Assistant, phase 5: the checks every automated message passes, at the last moment.

The problem: a follow-up planned on Monday for Wednesday can be wrong by
Wednesday. Priya may have replied. She may have bought the saree, said STOP,
or been taken over by the owner who is talking to her right now. The Pongal
offer may have ended. Meta may have paused the template. Sending anyway is
how a business annoys a customer it already won.

So nothing automated is sent on what was true when it was planned. Every
follow-up and every broadcast message is checked again, under the chat's
lock, right before it is queued, and once more in the worker right before
the network call (outbound.deliver_one). Each check that fails gives a plain
reason the owner can read: "Customer replied", "Sent STOP", "Owner took
over", "Offer ended", "Template paused by Meta".

What this cannot do: recall a message Meta has already accepted. Once
WhatsApp has it, it is delivered. What we can do, and do, is stop anything
still waiting: queued messages are withdrawn and unfinished AI replies are
thrown away (see inbox.take_over).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, update

from app.models.agent import Agent
from app.models.sales import (
    OUT_CANCELLED,
    OUT_DELIVERED,
    OUT_FAILED,
    OUT_QUEUED,
    OUT_READ,
    OUT_SENT,
    SalesCampaign,
    SalesContact,
    SalesConversation,
    SalesLead,
    SalesMessage,
    SalesSavedMessage,
    SalesSettings,
)
from app.models.sales_automation import SalesBroadcastRecipient, SalesFollowup
from app.services.sales import templates
from app.services.sales.config import SalesConfig, read_config
from app.services.sales.outbound import queue_message, window_open

AUTOMATION_PREFIXES = ("followup:", "broadcast:")

# Plain words for every reason something was not sent. Shown to the owner.
REASONS = {
    "rule_disabled": "The follow-up rule was switched off.",
    "rule_deleted": "The follow-up rule was deleted.",
    "opted_out": "The customer sent STOP.",
    "no_marketing_consent": "This is a promotion and the customer has not agreed to offers.",
    "customer_replied": "The customer replied, so this follow-up is no longer needed.",
    "lead_won": "The lead was won.",
    "lead_lost": "The lead was lost or the customer lost interest.",
    "stage_changed": "The lead moved to a stage this rule does not cover.",
    "owner_took_over": "A person took this chat over.",
    "promotions_paused": "Promotions are paused for this customer since a person took the chat over.",
    "campaign_ended": "The campaign or offer has ended.",
    "window_closed_no_template": "More than 24 hours since the customer last wrote, and no approved template is set.",
    "nothing_to_send": "Nothing to send: no saved message or template is set.",
    "template_unusable": "The template cannot be sent.",
    "saved_missing": "The saved message was deleted.",
    "daily_limit": "This customer already had the most automated messages allowed in 24 hours.",
    "not_connected": "This business's WhatsApp number is not connected.",
    "date_passed": "The date has passed.",
    "broadcast_cancelled": "The broadcast was cancelled.",
    "superseded": "A newer follow-up replaced this one.",
    "owner_cancelled": "Cancelled by a person.",
    "content_changed": "The template, its values or the business details it prints changed after this was "
                       "confirmed or prepared, so it was not sent.",
    "audience_changed": "The customer no longer matches the audience that was chosen.",
    "business_inactive": "This assistant is switched off.",
    "date_not_confirmed": "The date is only what the customer asked for. Nobody has confirmed it.",
    "date_in_question": "The customer asked for a different date. Waiting for a person to confirm which one is right.",
    "quiet_hours": "Waiting for quiet hours to end.",
}


@dataclass
class Decision:
    action: str  # send | cancel | skip | defer
    code: str = ""
    reason: str = ""
    defer_until: datetime | None = None
    wire: dict | None = None
    kind: str | None = None  # saved | template
    body: str | None = None
    record: dict = field(default_factory=dict)


def _no(action: str, code: str, extra: str = "") -> Decision:
    return Decision(action, code, (REASONS.get(code, code) + (" " + extra if extra else "")).strip())


# ---------------------------------------------------------------- time


def zone(cfg: SalesConfig) -> ZoneInfo:
    return ZoneInfo(cfg.automation.timezone)


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def quiet_until(now: datetime, start: str, end: str, tz: ZoneInfo) -> datetime | None:
    """When quiet hours end, if `now` is inside them; None if sending is fine now."""
    if start == end:
        return None
    local = now.astimezone(tz)
    s, e, t = _hm(start), _hm(end), local.time()
    inside = (t >= s or t < e) if s > e else (s <= t < e)
    if not inside:
        return None
    end_day = local.date()
    if s > e and t >= s:
        end_day = end_day + timedelta(days=1)
    return datetime.combine(end_day, e, tz).astimezone(timezone.utc)


def at_local(day, hhmm: str, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, _hm(hhmm), tz).astimezone(timezone.utc)


# ---------------------------------------------------------------- limits


def _automated_today(now: datetime, not_counted: tuple):
    return (SalesMessage.direction == "out",
            or_(*[SalesMessage.dedupe_key.startswith(p) for p in AUTOMATION_PREFIXES]),
            SalesMessage.status.notin_(not_counted), SalesMessage.created_at > now - timedelta(hours=24))


async def sent_today(db, conversation_id, now: datetime, *, exclude_message=None) -> int:
    """
    Automated follow-ups and broadcast messages to this customer in the last
    24 hours. While planning, messages still waiting count too. At the last
    moment (`exclude_message` given) only ones that have gone count, or two
    waiting messages would each block the other.
    """
    skip = (OUT_CANCELLED, OUT_FAILED) if exclude_message is None else (OUT_CANCELLED, OUT_FAILED, OUT_QUEUED)
    q = select(func.count()).select_from(SalesMessage).where(
        SalesMessage.conversation_id == conversation_id, *_automated_today(now, skip))
    if exclude_message is not None:
        q = q.where(SalesMessage.id != exclude_message)
    return (await db.execute(q)).scalar_one()


async def sent_today_many(db, agent_id, now: datetime) -> dict:
    """The same count for every chat of one business, in one query: conversation id -> count."""
    return dict((await db.execute(
        select(SalesMessage.conversation_id, func.count()).where(
            SalesMessage.agent_id == agent_id, *_automated_today(now, (OUT_CANCELLED, OUT_FAILED)))
        .group_by(SalesMessage.conversation_id))).all())


def _simulated(conversation: SalesConversation, contact: SalesContact) -> bool:
    return conversation.is_simulated or contact.is_simulated or contact.wa_id.startswith("sim-")


# ---------------------------------------------------------------- the content


def campaign_over(campaign: SalesCampaign | None, now: datetime) -> bool:
    return campaign is not None and (not campaign.is_active or campaign.archived_at is not None
                                     or campaign.ends_at <= now)


async def content_for(db, agent, cfg: SalesConfig, *, conversation: SalesConversation, contact: SalesContact,
                      lead: SalesLead | None, campaign: SalesCampaign | None, saved_message_id, template_id,
                      overrides: dict | None, now: datetime, template_only: bool = False,
                      mark_requested_dates: bool = True) -> Decision:
    """
    What to send: the saved message while the 24-hour window is open, else the
    approved template. Returns a Decision with action "send", or why not.
    """
    from app.services.sales.saved_messages import build_wire, media_of

    open_window = window_open(conversation.last_inbound_at, now)
    if saved_message_id and open_window and not template_only:
        row = (await db.execute(select(SalesSavedMessage).where(
            SalesSavedMessage.id == saved_message_id, SalesSavedMessage.agent_id == agent.id))).scalar_one_or_none()
        if row is not None:
            media = await media_of(db, agent.id, row.media_id) if row.media_id else None
            wire, msg_kind, record = build_wire(row, media, business_name=cfg.business.name,
                                                customer_name=contact.profile_name)
            part = wire.get(wire["type"]) or {}
            body = (wire["text"]["body"] if wire["type"] == "text" else
                    wire["interactive"]["body"]["text"] if wire["type"] == "interactive" else part.get("caption"))
            return Decision("send", wire=wire, kind="saved", body=body, record={**record, "msg_kind": msg_kind})
        if not template_id:
            return _no("skip", "saved_missing")
    if not template_id:
        return _no("skip", "window_closed_no_template" if not open_window else "nothing_to_send")
    mapping = await templates.get_mapping(db, agent.id, template_id)
    if mapping is None:
        return _no("skip", "template_unusable", "It was removed from this business's templates.")
    row = await templates.meta_row(db, agent, mapping.name, mapping.language)
    issues = templates.problems(row, mapping)
    if issues:
        return _no("skip", "template_unusable", issues[0][1])
    if templates.uses_campaign(mapping, overrides) and campaign_over(campaign, now):
        # "20% off till 15 Jan" must not go out on the 16th.
        return _no("skip", "campaign_ended")
    try:
        filled = templates.fill(row, mapping, templates.Context(
            cfg=cfg, contact=contact, lead=lead, campaign=campaign,
            mark_requested_dates=mark_requested_dates), overrides=overrides)
    except templates.TemplateError as exc:
        return _no("skip", "template_unusable", str(exc))
    return Decision("send", wire=filled.wire, kind="template", body=filled.text,
                    record={"template": {"name": row.name, "language": row.language, "category": row.category,
                                         "id": str(mapping.id)},
                            "buttons": [{"title": b["title"]} for b in filled.buttons if b["type"] == "QUICK_REPLY"],
                            "content": templates.fingerprint(row, mapping, cfg, overrides),
                            "overrides": overrides or {},
                            "msg_kind": "template", "marketing": templates.is_marketing(row)})


async def is_marketing_template(db, agent, template_id) -> bool:
    if not template_id:
        return False
    mapping = await templates.get_mapping(db, agent.id, template_id)
    if mapping is None:
        return False
    return templates.is_marketing(await templates.meta_row(db, agent, mapping.name, mapping.language))


# ---------------------------------------------------------------- queue, and keep the item in step


async def queue(db, *, conversation: SalesConversation, decision: Decision, dedupe_key: str, automation: dict,
                campaign_id=None, now: datetime) -> uuid.UUID | None:
    """Write the message down for the worker. The dedupe key makes a second attempt a no-op."""
    record = {k: v for k, v in decision.record.items() if k != "msg_kind"}
    record["automation"] = automation
    msg_id = await queue_message(
        db, agent_id=conversation.agent_id, conversation_id=conversation.id, wire=decision.wire,
        kind=decision.record.get("msg_kind") or decision.kind or "text", body=decision.body, sender="rule",
        dedupe_key=dedupe_key, record=record, now=now)
    if msg_id is None:
        msg_id = (await db.execute(select(SalesMessage.id).where(
            SalesMessage.conversation_id == conversation.id, SalesMessage.dedupe_key == dedupe_key))).scalar_one()
    elif campaign_id is not None:
        await db.execute(update(SalesMessage).where(SalesMessage.id == msg_id).values(campaign_id=campaign_id))
    return msg_id


# A message's final answer -> the follow-up's or recipient's. Delivered and
# read are both "sent" here; the message keeps the finer detail.
_ITEM_STATUS = {"sent": "sent", "delivered": "sent", "read": "sent", "failed": "failed",
                "uncertain": "uncertain", "cancelled": "cancelled"}
# Which answers may still be replaced by a later one. WhatsApp can accept a
# message and then report minutes later that it could not deliver it, and an
# "uncertain" one is usually settled by its delivery report.
_FROM = {"sent": ("claimed", "uncertain", "failed"), "failed": ("claimed", "uncertain", "sent"),
         "uncertain": ("claimed",), "cancelled": ("claimed",)}


async def sync_from_message(db, automation: dict | None, message_id, message_status: str, now: datetime, *,
                            code: str | None = None, reason: str | None = None) -> None:
    """Move the follow-up or broadcast recipient on, now that its message has a final answer."""
    if not automation or message_status not in _ITEM_STATUS:
        return
    status = _ITEM_STATUS[message_status]
    try:
        item_id = uuid.UUID(str(automation.get("id")))
    except (ValueError, TypeError):
        return
    values: dict = {"status": status, "updated_at": now}
    if status == "sent":
        values.update(sent_at=now, reason_code="", reason="")
    elif status == "failed":
        # Not sent after all: it must not be counted as sent.
        values.update(sent_at=None, reason_code=(code or "failed")[:30],
                      reason=reason or "WhatsApp could not deliver it.")
    elif status == "uncertain":
        values.update(reason_code="uncertain",
                      reason="The worker stopped before WhatsApp's answer was recorded. It may or may not have "
                             "arrived. Not resent, to avoid sending it twice.")
    elif code:
        values.update(reason_code=code[:30], reason=reason or REASONS.get(code, code))
    if automation.get("kind") == "followup":
        values["finished_at"] = now
        await db.execute(update(SalesFollowup).where(
            SalesFollowup.id == item_id, SalesFollowup.status.in_(_FROM[status]),
            SalesFollowup.message_id == message_id).values(**values))
    elif automation.get("kind") == "broadcast":
        await db.execute(update(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.id == item_id, SalesBroadcastRecipient.status.in_(_FROM[status]),
            SalesBroadcastRecipient.message_id == message_id).values(**values))


SKIP_CODES = {"no_marketing_consent", "promotions_paused", "window_closed_no_template", "daily_limit",
              "not_connected", "template_unusable", "date_passed", "nothing_to_send", "saved_missing",
              "content_changed", "audience_changed", "business_inactive", "date_not_confirmed"}


async def stop_item(db, automation: dict | None, message_id, code: str, reason: str, now: datetime) -> None:
    """The worker refused an automated message at the last moment: say why on its follow-up or recipient."""
    if not automation:
        return
    status = "skipped" if code in SKIP_CODES else "cancelled"
    try:
        item_id = uuid.UUID(str(automation.get("id")))
    except (ValueError, TypeError):
        return
    values = {"status": status, "reason_code": code[:30], "reason": reason, "updated_at": now}
    if automation.get("kind") == "followup":
        await db.execute(update(SalesFollowup).where(SalesFollowup.id == item_id, SalesFollowup.message_id == message_id,
                                                     SalesFollowup.status == "claimed")
                         .values(**values, finished_at=now))
    elif automation.get("kind") == "broadcast":
        await db.execute(update(SalesBroadcastRecipient).where(
            SalesBroadcastRecipient.id == item_id, SalesBroadcastRecipient.message_id == message_id,
            SalesBroadcastRecipient.status == "claimed").values(**values))


async def reconcile(db, now: datetime) -> int:
    """
    The safety net: any follow-up or recipient whose status disagrees with
    its message's final answer is brought into line. Covers a worker that
    stopped between sending and writing down the result, and an answer
    WhatsApp changed later.
    """
    moved = 0
    for model in (SalesFollowup, SalesBroadcastRecipient):
        rows = (await db.execute(
            select(model.id, model.message_id, SalesMessage.status, SalesMessage.payload, SalesMessage.error_code,
                   SalesMessage.error)
            .join(SalesMessage, SalesMessage.id == model.message_id)
            .where(or_(
                (model.status == "claimed") & SalesMessage.status.in_(tuple(_ITEM_STATUS)),
                (model.status == "uncertain") & SalesMessage.status.in_((OUT_SENT, OUT_DELIVERED, OUT_READ, OUT_FAILED)),
                (model.status == "sent") & (SalesMessage.status == OUT_FAILED),
                (model.status == "failed") & SalesMessage.status.in_((OUT_DELIVERED, OUT_READ)),
            )).limit(500))).all()
        for r in rows:
            auto = (r.payload or {}).get("automation")
            await sync_from_message(db, auto, r.message_id, r.status, now, code=r.error_code, reason=r.error)
            moved += 1
    return moved


# ---------------------------------------------------------------- stopping what is waiting


async def _withdraw_queued(db, ids: list, code: str, now: datetime) -> None:
    if ids:
        await db.execute(update(SalesMessage).where(SalesMessage.id.in_(ids), SalesMessage.status == OUT_QUEUED)
                         .values(status=OUT_CANCELLED, error_code=code[:40], error=REASONS.get(code, code),
                                 updated_at=now))


async def cancel_followups(db, *, code: str, now: datetime, conversation_id=None, contact_id=None, lead_id=None,
                           followup_id=None, only_cancel_on_reply: bool = False, reason: str | None = None) -> int:
    """
    Cancel waiting follow-ups: those not yet sent, and those queued but not
    yet picked up by the worker (their message is withdrawn too). A message
    the worker is already sending is not touched: it finishes, honestly.
    """
    from app.models.sales_automation import SalesFollowupRule

    q = select(SalesFollowup.id, SalesFollowup.message_id, SalesFollowup.status).where(
        SalesFollowup.status.in_(("scheduled", "claimed")))
    if followup_id is not None:
        q = q.where(SalesFollowup.id == followup_id)
    if conversation_id is not None:
        q = q.where(SalesFollowup.conversation_id == conversation_id)
    if contact_id is not None:
        q = q.where(SalesFollowup.contact_id == contact_id)
    if lead_id is not None:
        q = q.where(SalesFollowup.lead_id == lead_id)
    if only_cancel_on_reply:
        q = q.join(SalesFollowupRule, SalesFollowupRule.id == SalesFollowup.rule_id).where(
            SalesFollowupRule.cancel_on_reply.is_(True))
    rows = (await db.execute(q.with_for_update(of=SalesFollowup))).all()
    if not rows:
        return 0
    msg_ids = [r.message_id for r in rows if r.message_id]
    sending = set()
    if msg_ids:
        sending = set((await db.execute(select(SalesMessage.id).where(
            SalesMessage.id.in_(msg_ids), SalesMessage.status.notin_((OUT_QUEUED, OUT_CANCELLED))))).scalars().all())
    await _withdraw_queued(db, [m for m in msg_ids if m not in sending], code, now)
    ids = [r.id for r in rows if r.message_id not in sending or r.message_id is None]
    if ids:
        await db.execute(update(SalesFollowup).where(SalesFollowup.id.in_(ids)).values(
            status="cancelled", reason_code=code, reason=reason or REASONS.get(code, code),
            finished_at=now, updated_at=now))
    return len(ids)


async def cancel_recipients(db, *, code: str, now: datetime, conversation_id=None, contact_id=None,
                            broadcast_id=None) -> int:
    """Broadcast messages not yet sent to this customer are dropped, with the reason."""
    q = select(SalesBroadcastRecipient.id, SalesBroadcastRecipient.message_id).where(
        SalesBroadcastRecipient.status.in_(("pending", "claimed")))
    if conversation_id is not None:
        q = q.where(SalesBroadcastRecipient.conversation_id == conversation_id)
    if contact_id is not None:
        q = q.where(SalesBroadcastRecipient.contact_id == contact_id)
    if broadcast_id is not None:
        q = q.where(SalesBroadcastRecipient.broadcast_id == broadcast_id)
    rows = (await db.execute(q.with_for_update(of=SalesBroadcastRecipient))).all()
    if not rows:
        return 0
    msg_ids = [r.message_id for r in rows if r.message_id]
    sending = set()
    if msg_ids:
        sending = set((await db.execute(select(SalesMessage.id).where(
            SalesMessage.id.in_(msg_ids), SalesMessage.status.notin_((OUT_QUEUED, OUT_CANCELLED))))).scalars().all())
    await _withdraw_queued(db, [m for m in msg_ids if m not in sending], code, now)
    ids = [r.id for r in rows if r.message_id not in sending or r.message_id is None]
    status = "cancelled" if code == "broadcast_cancelled" else "skipped"
    if ids:
        await db.execute(update(SalesBroadcastRecipient).where(SalesBroadcastRecipient.id.in_(ids)).values(
            status=status, reason_code=code, reason=REASONS.get(code, code), updated_at=now))
    return len(ids)


REPLY_WINDOW = timedelta(days=7)
# WhatsApp stamps the customer's messages to the second and ours are finer,
# so a reply in the same second may look a moment older than our message.
_CLOCK_SLACK = timedelta(seconds=2)
_ITEMS = {"followup": SalesFollowup, "broadcast": SalesBroadcastRecipient}


async def on_customer_message(db, conversation: SalesConversation, message, now: datetime, *,
                              stopping: bool = False, credit: bool = True) -> None:
    """
    A customer wrote. Follow-ups waiting for a reply are no longer needed,
    and if this answers one of our messages, that ONE message is credited.

    The problem: Priya got a follow-up on Monday and the Pongal broadcast on
    Wednesday. On Thursday she wrote "yes". Counting that as an answer to both
    makes both look twice as good as they are. So one message is credited:

      exact     her message names it: she used WhatsApp's reply arrow, or
                tapped a button on it (WhatsApp sends us its id)
      inferred  she just wrote, and it was the last thing we had sent her,
                within 7 days. A good guess, and always shown as one.

    If she names a message that is not automated, or the last thing we sent
    was an ordinary reply, no follow-up or broadcast is credited.

    `stopping`: the message is STOP. Then nothing is cancelled or credited
    here; the opt-out that follows cancels everything with the reason "the
    customer sent STOP". `credit` False: STOP or "stop promotions", counted as
    an unsubscribe (credit_unsubscribe), not as a reply.
    """
    if not stopping:
        await cancel_followups(db, code="customer_replied", now=now, conversation_id=conversation.id,
                               only_cancel_on_reply=True)
    original = await _named_message(db, conversation, message)
    auto = ((original.payload or {}).get("automation") if original else None) or None
    if auto:
        message.payload = {**(message.payload or {}), "in_reply_to": {
            **auto, "message_id": str(original.id), "match": "exact",
            "template": ((original.payload or {}).get("template") or {}).get("name")}}
    if stopping or not credit:
        return
    match = "exact"
    if original is None:
        if ((message.payload or {}).get("context") or {}).get("id"):
            return  # it names a message we do not have: not one of these
        original, match = await _last_sent_before(db, conversation, message.received_at or now), "inferred"
        auto = ((original.payload or {}).get("automation") if original else None) or None
    model = _ITEMS.get((auto or {}).get("kind"))
    if model is None:
        return
    # Only this item, only once. A message that was answered did arrive, so
    # one whose delivery was uncertain can be credited too.
    await db.execute(update(model).where(
        model.message_id == original.id, model.conversation_id == conversation.id,
        model.status.in_(("sent", "uncertain")), model.replied_at.is_(None))
        .values(replied_at=now, reply_match=match, reply_message_id=message.id, updated_at=now))


async def _named_message(db, conversation: SalesConversation, message) -> SalesMessage | None:
    """The message of ours this one points at, by WhatsApp's own id. Only in this chat."""
    ctx = ((message.payload or {}).get("context") or {}).get("id")
    if not ctx:
        return None
    return (await db.execute(select(SalesMessage).where(
        SalesMessage.wa_message_id == str(ctx), SalesMessage.conversation_id == conversation.id,
        SalesMessage.direction == "out"))).scalar_one_or_none()


async def _last_sent_before(db, conversation: SalesConversation, at: datetime) -> SalesMessage | None:
    """The last thing the customer had received from us when they wrote, if within 7 days."""
    sent = func.coalesce(SalesMessage.sent_at, SalesMessage.sending_started_at, SalesMessage.created_at)
    return (await db.execute(
        select(SalesMessage).where(
            SalesMessage.conversation_id == conversation.id, SalesMessage.direction == "out",
            SalesMessage.status.in_((OUT_SENT, OUT_DELIVERED, OUT_READ)),
            sent <= at + _CLOCK_SLACK, sent > at - REPLY_WINDOW)
        .order_by(sent.desc(), SalesMessage.created_at.desc()).limit(1))).scalar_one_or_none()


async def credit_unsubscribe(db, conversation: SalesConversation, message, now: datetime) -> None:
    """
    STOP, or "stop promotions": counted against one broadcast at most. The one
    the customer named, else the latest one they got in the last 7 days.
    """
    R = SalesBroadcastRecipient
    named = await _named_message(db, conversation, message)
    at = message.received_at or now
    q = select(R.id).where(R.conversation_id == conversation.id, R.status.in_(("sent", "uncertain")))
    if named is not None and ((named.payload or {}).get("automation") or {}).get("kind") == "broadcast":
        q = q.where(R.message_id == named.id)
    else:
        q = q.where(R.sent_at <= at + _CLOCK_SLACK, R.sent_at > at - REPLY_WINDOW).order_by(R.sent_at.desc())
    rid = (await db.execute(q.limit(1))).scalar_one_or_none()
    if rid is not None:
        await db.execute(update(R).where(R.id == rid, R.unsubscribed_at.is_(None))
                         .values(unsubscribed_at=now, updated_at=now))


async def on_takeover(db, conversation: SalesConversation, now: datetime) -> int:
    """A person took the chat over: nothing automated waits for it, and promotions pause."""
    conversation.promotions_paused_at = conversation.promotions_paused_at or now
    n = await cancel_followups(db, code="owner_took_over", now=now, conversation_id=conversation.id)
    n += await cancel_recipients(db, code="owner_took_over", now=now, conversation_id=conversation.id)
    return n


async def on_opt_out(db, contact: SalesContact, now: datetime, *, marketing_only: bool = False) -> int:
    """STOP: everything automated to this customer is cancelled. Stop-promotions: only promotions."""
    if marketing_only:
        from app.models.sales_automation import SalesFollowupRule

        rule_ids = (await db.execute(select(SalesFollowupRule.id).where(
            SalesFollowupRule.agent_id == contact.agent_id, SalesFollowupRule.purpose == "marketing"))).scalars().all()
        n = 0
        if rule_ids:
            rows = (await db.execute(select(SalesFollowup.id).where(
                SalesFollowup.contact_id == contact.id, SalesFollowup.rule_id.in_(rule_ids),
                SalesFollowup.status == "scheduled"))).scalars().all()
            if rows:
                await db.execute(update(SalesFollowup).where(SalesFollowup.id.in_(rows)).values(
                    status="cancelled", reason_code="no_marketing_consent",
                    reason=REASONS["no_marketing_consent"], finished_at=now, updated_at=now))
                n += len(rows)
        return n + await cancel_recipients(db, code="no_marketing_consent", now=now, contact_id=contact.id)
    n = await cancel_followups(db, code="opted_out", now=now, contact_id=contact.id)
    return n + await cancel_recipients(db, code="opted_out", now=now, contact_id=contact.id)


# ---------------------------------------------------------------- the last check, in the worker


async def recheck_at_send(db, message: SalesMessage, conversation: SalesConversation, contact: SalesContact,
                          now: datetime) -> Decision | None:
    """
    Called by the worker under the chat lock, just before the network call.
    None: send it. "defer": not now, at `defer_until`. Anything else: never.

    The same questions as when it was queued (followups.why_stop,
    broadcasts.why_stop), asked again, because minutes or a night may have
    passed in between: the worker was down, or WhatsApp said "try later".
    """
    from app.services.sales import broadcasts, followups

    payload = message.payload or {}
    auto = payload.get("automation") or {}
    try:
        item_id = uuid.UUID(str(auto.get("id")))
    except ValueError:
        return _no("cancel", "rule_deleted")
    # Read afresh: the owner may have changed any of these since.
    agent = (await db.execute(select(Agent).where(Agent.id == message.agent_id))).scalar_one()
    settings_row = await db.get(SalesSettings, message.agent_id)
    cfg = read_config(settings_row.config if settings_row else None)
    lead = await db.get(SalesLead, conversation.lead_id) if conversation.lead_id else None

    if auto.get("kind") == "broadcast":
        stop = await broadcasts.why_stop(db, item_id, conversation, contact, lead, agent, cfg, now)
        quiet = (cfg.automation.quiet_start, cfg.automation.quiet_end)
    else:
        stop, quiet = await followups.recheck(db, item_id, conversation, contact, agent, cfg, now,
                                              marketing=bool(payload.get("marketing")))
    if stop is not None:
        return stop

    if (payload.get("wire") or {}).get("type") == "template":
        stop = await _template_still_same(db, agent, cfg, payload, lead, now)
        if stop is not None:
            return stop
    else:
        if not window_open(conversation.last_inbound_at, now):
            return Decision("skip", "window_closed_no_template",
                            "The 24-hour window closed before this saved message could be sent.")
        if payload.get("saved_message_id"):
            gone = (await db.execute(select(SalesSavedMessage.id).where(
                SalesSavedMessage.id == uuid.UUID(str(payload["saved_message_id"])),
                SalesSavedMessage.agent_id == agent.id))).scalar_one_or_none() is None
            if gone:
                return _no("skip", "saved_missing")
    until = quiet_until(now, *quiet, zone(cfg))
    if until is not None:
        return Decision("defer", "quiet_hours", REASONS["quiet_hours"], defer_until=until)
    if await sent_today(db, conversation.id, now, exclude_message=message.id) >= cfg.automation.daily_limit:
        return _no("skip", "daily_limit")
    return None


async def _template_still_same(db, agent, cfg: SalesConfig, payload: dict, lead: SalesLead | None,
                               now: datetime) -> Decision | None:
    """Still approved by Meta, still switched on, and word for word what was prepared."""
    used = payload.get("template") or {}
    mapping = await templates.get_mapping(db, agent.id, used.get("id"))
    if mapping is None:
        return _no("skip", "template_unusable", "It was removed from this business's templates.")
    row = await templates.meta_row(db, agent, mapping.name, mapping.language)
    issues = templates.problems(row, mapping)
    if issues:
        return _no("skip", "template_unusable", issues[0][1])
    overrides = payload.get("overrides") or None
    if payload.get("content") != templates.fingerprint(row, mapping, cfg, overrides):
        return _no("skip", "content_changed")
    if templates.uses_campaign(mapping, overrides) and lead is not None:
        cid = lead.current_campaign_id or lead.first_campaign_id
        if cid and campaign_over(await db.get(SalesCampaign, cid), now):
            return _no("skip", "campaign_ended")
    return None
