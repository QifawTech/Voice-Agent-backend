"""
Sales Assistant — the worker's part: claim, decide, think, record, deliver.

For one conversation, in this order:

  1. Claim every `pending` customer message in the chat (→ `processing`).
  2. In ONE transaction: decide each message in order (decision.py). Fixed
     replies (welcome, saved messages, button answers, STOP) are written down
     as `queued`; opt-outs and flags are recorded. A message that needs the AI
     becomes `awaiting_ai`; every other message becomes `processed`.
  3. If any message is `awaiting_ai`: build the chat's memory, and run the AI
     (ai.py) with NO lock held, because it can take seconds.
  4. In a second transaction, with the chat row locked, check the world has
     not moved on while the AI was thinking:
       - the messages are still `awaiting_ai` (no other worker answered them);
       - the customer has not sent something newer (if so, answer everything
         together instead, so the reply is not already out of date);
       - the owner has not taken over, the customer has not opted out;
       - every price the AI used is still the price in the database (an owner
         may have edited it, or an offer may have just ended). If not, the AI
         runs once more with fresh figures.
     Only then is the AI reply written down as `queued`, with the facts it was
     built from, and the AI's requests applied (save details, send photos,
     ask the owner).
  5. Send what is queued (outbound.py).

Campaigns (phase 3, see campaigns.py) slot into step 2: each message is
checked for this business's campaign codes and ad ids, an arrival is written
down once, and the chat remembers which campaign this visit belongs to. A
LIVE campaign then changes the welcome (2), and the AI's instructions and the
offers it may quote (3 and 4). Its liveness is checked again in step 4 with
the clock at that moment, so a campaign that ends while the AI is thinking
does not get its discount sent.

Why this survives a crash at any point
--------------------------------------
  - After 1: messages sit in `processing`; the sweeper resets them.
  - During 2 or 4: the transaction rolls back, as if it never ran.
  - During 3 (the AI): messages sit in `awaiting_ai`; the sweeper hands the
    chat to a worker again and the AI runs again. Nothing was sent, so
    nothing can be doubled.
  - After 4: replies are `queued` in Postgres; the sweeper sends them.
  - Every reply has a dedupe key ("ai:<customer message id>"), unique per
    chat, so handling the same message twice cannot write two replies.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.orm import lazyload

from app.logger import get_logger
from app.models.agent import Agent
from app.models.sales import (
    INBOUND_AWAITING_AI,
    INBOUND_PENDING,
    INBOUND_PROCESSED,
    INBOUND_PROCESSING,
    OUT_QUEUED,
    SalesContact,
    SalesConversation,
    SalesAttentionEvent,
    SalesMessage,
    SalesSettings,
)
from app.services.sales import automation, campaigns, catalog, consent, leads, memory, notify, templates
from app.services.sales.guard import mentions
from app.services.sales.ai import get_llm, run_turn
from app.services.sales.config import SalesConfig, read_config, render
from app.services.sales.decision import ChatState, Incoming, TappedButton, decide, is_stop
from app.services.sales.outbound import deliver_conversation, queue_message, queue_text
from app.services.sales.saved_messages import (
    build_wire,
    find_button,
    link_wire,
    media_of,
    media_wire,
    saved_of,
)
from app.services.sales.tools import SalesTools

logger = get_logger(__name__)

STUCK_PROCESSING = timedelta(minutes=5)
STUCK_AWAITING_AI = timedelta(minutes=2)
PENDING_GRACE = timedelta(seconds=30)
MAX_PASSES = 3
# A message whose handling keeps crashing. The sweeper gives it back every few
# minutes; without a limit it would come back forever, and if the crash is
# after the AI answered, every round would pay for the AI again.
ALONE_AFTER = 3    # tries, then each message is decided on its own
MAX_TRIES = 8      # tries, then it goes to the owner


@dataclass
class ProcessReport:
    handled: int = 0
    queued: int = 0
    flagged: int = 0
    opted_out: bool = False
    ai_runs: int = 0
    ai_replied: bool = False
    escalated: bool = False
    discarded_stale: int = 0
    notified: list = field(default_factory=list)
    context_source: str | None = None
    delivered: list[str] = field(default_factory=list)
    _seq: int = 0

    def tick(self, now: datetime) -> datetime:
        """`now`, a microsecond later for each reply, so replies keep their order."""
        self._seq += 1
        return now + timedelta(microseconds=self._seq)


async def _needs_human(db, conversation, reason: str, now: datetime, *, cfg: SalesConfig | None = None,
                       question: str | None = None, code: str = "other", message_id=None):
    """
    Hand a question to a person.

    Three records: the chat is flagged (the inbox's "waiting for you"), a
    dated attention event (for campaign analytics), and an escalation the
    owner can resolve. The same open question asked again is the same
    escalation, so the owner is told once. The assistant keeps answering
    the customer's other questions, unless the owner chose to pause it.
    """
    conversation.needs_attention = True
    conversation.attention_reason = reason
    db.add(SalesAttentionEvent(agent_id=conversation.agent_id, conversation_id=conversation.id,
                               campaign_id=conversation.campaign_id, reason=reason[:1000], at=now))
    esc, is_new = await leads.escalate(db, conversation, question=question or reason, reason_code=code,
                                       reason=reason, now=now, message_id=message_id)
    if is_new and cfg is not None and cfg.pause_ai_on_escalation and conversation.mode == "ai":
        conversation.mode = "human"
        conversation.taken_over_at = now
        conversation.taken_over_by = None
        lead = await leads.current_lead(db, conversation)
        if lead is not None:
            leads.activity(db, lead, "taken_over", leads.SYSTEM, now,
                           {"why": "Paused for this question, as set in Settings.", "escalation_id": str(esc.id)})
    return esc, is_new


def _campaign_cfg(cfg: SalesConfig, ctx) -> SalesConfig:
    """The business's settings with the campaign's welcome in place of its own."""
    if ctx is None:
        return cfg
    if ctx.welcome_saved_message_id:
        return cfg.model_copy(update={"welcome_saved_message_id": ctx.welcome_saved_message_id,
                                      "welcome_message": ctx.welcome_text or cfg.welcome_message})
    if ctx.welcome_text:
        return cfg.model_copy(update={"welcome_saved_message_id": "", "welcome_message": ctx.welcome_text})
    return cfg


def _wire_text(wire: dict) -> str | None:
    t = wire.get("type")
    if t == "text":
        return wire["text"]["body"]
    if t == "interactive":
        return wire["interactive"]["body"]["text"]
    part = wire.get(t) or {}
    return part.get("caption")


async def _queue_fixed(db, action, *, cfg: SalesConfig, conversation, contact, reply_to_id, now, report) -> int:
    """Write down one fixed (non-AI) reply. Returns how many were queued."""
    common = dict(agent_id=conversation.agent_id, conversation_id=conversation.id, sender="rule",
                  dedupe_key=action.dedupe_key, reply_to_id=reply_to_id, now=report.tick(now))
    if action.type == "send_text":
        return 1 if await queue_text(db, body=action.text, **common) else 0

    if action.type == "send_saved":
        row = await saved_of(db, conversation.agent_id, action.saved_message_id)
        if row is None:
            if action.text:  # a welcome whose saved message was deleted: the welcome text
                return 1 if await queue_text(db, body=action.text, **common) else 0
            await _needs_human(db, conversation, "A button points at a saved message that was deleted.", now,
                               cfg=cfg, code="setup_problem")
            return 0
        media = await media_of(db, conversation.agent_id, row.media_id) if row.media_id else None
        wire, kind, record = build_wire(row, media, business_name=cfg.business.name,
                                        customer_name=contact.profile_name)
    elif action.type == "send_media":
        media = await media_of(db, conversation.agent_id, action.media_id)
        if media is None:
            await _needs_human(db, conversation, "A button points at a photo or PDF that was deleted.", now,
                               cfg=cfg, code="setup_problem")
            return 0
        caption = render(action.text, business_name=cfg.business.name,
                         customer_name=contact.profile_name) if action.text else None
        wire, kind, record = media_wire(media, caption)
    elif action.type == "send_link":
        wire, kind, record = link_wire(action.url, action.text)
    else:
        return 0
    queued = await queue_message(db, wire=wire, kind=kind, body=_wire_text(wire), record=record, **common)
    return 1 if queued else 0


async def _lock_chat(db, conversation_id):
    conversation = (
        await db.execute(
            select(SalesConversation)
            # The contact is locked on its own below. Loading it here too would
            # put it on the nullable side of an outer join, which Postgres
            # refuses to lock.
            .options(lazyload(SalesConversation.contact))
            .where(SalesConversation.id == conversation_id)
            .with_for_update(of=SalesConversation)
        )
    ).scalar_one()
    contact = (
        await db.execute(
            select(SalesContact)
            .where(SalesContact.id == conversation.contact_id, SalesContact.agent_id == conversation.agent_id)
            .with_for_update()
        )
    ).scalar_one()
    agent = await db.get(Agent, conversation.agent_id)
    settings_row = await db.get(SalesSettings, conversation.agent_id)
    return conversation, contact, agent, read_config(settings_row.config if settings_row else None)


def _active(agent) -> bool:
    return bool(agent and agent.is_active and agent.deleted_at is None and agent.type == "sales")


async def process_conversation(session_factory, conversation_id, *, sender, redis=None, llm=None,
                               now=None, notifier=None) -> ProcessReport:
    report = ProcessReport()
    for _ in range(MAX_PASSES):
        again = await _one_pass(session_factory, conversation_id, sender=sender, redis=redis, llm=llm,
                                now=now or datetime.now(timezone.utc), report=report)
        if not again:
            break
    report.delivered = await deliver_conversation(
        session_factory, conversation_id, sender=sender, now=now or datetime.now(timezone.utc)
    )
    if notifier is not None:
        # After everything is committed: tell the owner about NEW open
        # questions, each at most once. Test chats never notify anyone.
        report.notified = await notify.pending(session_factory, conversation_id, notifier,
                                               now=now or datetime.now(timezone.utc))
    if report.handled or report.ai_runs:
        logger.info("sales_conversation_processed", conversation_id=str(conversation_id),
                    handled=report.handled, queued=report.queued, flagged=report.flagged,
                    ai_runs=report.ai_runs, escalated=report.escalated)
    return report


async def _one_pass(session_factory, conversation_id, *, sender, redis, llm, now, report) -> bool:
    """One round of claim → decide → AI. Returns True if it should run again."""
    # ---- 1. claim
    async with session_factory() as db:
        claimed = (
            await db.execute(
                update(SalesMessage)
                .where(SalesMessage.conversation_id == conversation_id,
                       SalesMessage.direction == "in",
                       SalesMessage.status == INBOUND_PENDING)
                .values(status=INBOUND_PROCESSING, processing_started_at=now, updated_at=now,
                        attempts=SalesMessage.attempts + 1)
                .returning(SalesMessage.id, SalesMessage.attempts, SalesMessage.received_at)
            )
        ).all()
        await db.commit()

    # ---- 2. decide and record, all or nothing
    if claimed:
        tries = max(c.attempts for c in claimed)
        if tries <= ALONE_AFTER:
            await _decide_claimed(session_factory, conversation_id, [c.id for c in claimed], now=now, report=report)
        else:
            await _decide_one_by_one(session_factory, conversation_id, claimed, now=now, report=report)

    # ---- 3 and 4. the AI, if anything is waiting for it
    return await _answer_with_ai(session_factory, conversation_id, redis=redis, llm=llm, now=now,
                                 report=report)


async def _decide_one_by_one(session_factory, conversation_id, claimed, *, now, report) -> None:
    """
    These messages were claimed together before and the handling crashed. One
    of them may be the cause, and a STOP sent after it must not wait behind it:
    each is decided on its own, and the one that still fails is given up on.
    """
    for c in sorted(claimed, key=lambda c: (c.received_at is None, c.received_at or now)):
        try:
            await _decide_claimed(session_factory, conversation_id, [c.id], now=now, report=report)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sales_message_failed", message_id=str(c.id), attempts=c.attempts, error=str(exc))
            if c.attempts >= MAX_TRIES:
                await _give_up_on(session_factory, conversation_id, [c.id], now=now, report=report)


async def _give_up_on(session_factory, conversation_id, message_ids, *, now, report) -> None:
    """Stop retrying. The chat waits for the owner, who can read it and answer."""
    async with session_factory() as db:
        # The chat first, then its messages: the order every other step uses.
        conversation, _, _, cfg = await _lock_chat(db, conversation_id)
        await db.execute(update(SalesMessage).where(SalesMessage.id.in_(message_ids)).values(
            status=INBOUND_PROCESSED, processed_at=now, updated_at=now,
            error="Handling this message failed several times, so the assistant stopped trying."))
        last = await db.get(SalesMessage, message_ids[-1])
        await _needs_human(db, conversation, "The assistant could not process a message after several tries. "
                           "Please read it and answer.", now, cfg=cfg, question=(last.body or f"[{last.kind}]")[:500],
                           code="setup_problem", message_id=last.id)
        await db.commit()
    report.flagged += 1
    logger.error("sales_message_given_up", conversation_id=str(conversation_id), count=len(message_ids))


async def _decide_claimed(session_factory, conversation_id, claimed, *, now, report) -> None:
    async with session_factory() as db:
        conversation, contact, agent, cfg = await _lock_chat(db, conversation_id)
        handled_before = (
            await db.execute(
                select(func.count()).select_from(SalesMessage).where(
                    SalesMessage.conversation_id == conversation_id,
                    SalesMessage.direction == "in",
                    SalesMessage.status.in_((INBOUND_PROCESSED, INBOUND_AWAITING_AI)),
                )
            )
        ).scalar_one()
        messages = (
            await db.execute(
                select(SalesMessage).where(SalesMessage.id.in_(claimed))
                .order_by(SalesMessage.received_at, SalesMessage.created_at)
            )
        ).scalars().all()
        state = ChatState(
            agent_active=_active(agent), mode=conversation.mode,
            opted_out=contact.opted_out_at is not None, customer_name=contact.profile_name,
            last_handled_at=conversation.last_processed_inbound_at, handled_before=handled_before,
        )
        known_campaigns = await campaigns.agent_campaigns(db, conversation.agent_id)
        labels = cfg.objective_labels()
        gap = timedelta(hours=cfg.new_conversation_gap_hours)

        for message in messages:
            payload = message.payload or {}
            button_id = payload.get("button_id") or payload.get("button_payload")
            incoming = Incoming(id=str(message.id), kind=message.kind, text=message.body,
                                received_at=message.received_at or now, button_id=button_id)
            entry, ctx, prefilled = await _campaign_step(db, message, payload, conversation, contact, state,
                                                         known_campaigns, labels, gap, now)
            payload = message.payload or {}
            if state.opted_out:
                # She said STOP. Her arrival is still written down, but no
                # campaign welcome or promotion goes to her: only what the
                # assistant would send anyone who writes in.
                ctx = None
            await _lead_step(db, message, conversation, contact, agent, cfg, state, now)
            msg_cfg = _campaign_cfg(cfg, ctx)
            msg_state = replace(state, campaign_entry=entry and ctx is not None, prefilled=prefilled)
            tapped = None
            if message.kind in ("button", "interactive") and button_id:
                found = await find_button(db, conversation.agent_id, button_id)
                if found:
                    tapped = TappedButton(found.id, found.title, found.action)
                else:
                    # A quick-reply button on one of this business's templates (phase 5).
                    tb = await templates.find_button(db, conversation.agent_id, button_id, message.body)
                    if tb:
                        tapped = TappedButton(tb.id, tb.title, tb.action)
            actions = decide(msg_cfg, msg_state, incoming, tapped)
            if message.kind != "reaction":
                # Phase 5: a reply cancels follow-ups that were waiting for one,
                # and credits the one message it answers. STOP and "stop
                # promotions" are not replies, whether typed or tapped: they
                # count as an unsubscribe, against at most one broadcast.
                kinds = {a.type for a in actions}
                stopping = "opt_out" in kinds or (message.kind == "text"
                                                  and is_stop(message.body, cfg.extra_stop_words))
                leaving = stopping or "marketing_off" in kinds
                await automation.on_customer_message(db, conversation, message, now, stopping=stopping,
                                                     credit=not leaving)
                if leaving:
                    await automation.credit_unsubscribe(db, conversation, message, now)
                payload = message.payload or {}
            needs_ai = None
            for action in actions:
                if action.type == "ask_ai":
                    needs_ai = action
                elif action.type == "opt_out":
                    contact.opted_out_at = now
                    contact.opt_out_reason = action.reason
                    await consent.on_stop(db, contact, reason=action.reason or "STOP", now=now, message_id=message.id)
                    await automation.on_opt_out(db, contact, now)
                    report.opted_out = True
                    state = replace(state, opted_out=True)
                    msg_state = replace(msg_state, opted_out=True)
                elif action.type == "opt_in":
                    # START lifts the STOP. It gives back marketing consent only
                    # if they had it before the STOP (a resubscription); someone
                    # who never agreed to offers has not agreed now (phase 5,
                    # consent.on_start). Both are recorded.
                    contact.opted_out_at = None
                    contact.opt_out_reason = f"{contact.opt_out_reason or 'STOP'}; resumed by START {now:%Y-%m-%d}"[:1000]
                    await consent.on_start(db, contact, now=now, message_id=message.id, text=message.body or "")
                    state = replace(state, opted_out=False)
                    msg_state = replace(msg_state, opted_out=False)
                elif action.type == "marketing_off":
                    consent.revoke(db, contact, source="template_button", reason=action.reason or "", now=now,
                                   message_id=message.id)
                    await automation.on_opt_out(db, contact, now, marketing_only=True)
                elif action.type == "marketing_on":
                    if contact.opted_out_at is None:
                        consent.grant(db, contact, source="customer_button",
                                      scope=render(cfg.automation.consent_scope, business_name=cfg.business.name,
                                                   customer_name=None),
                                      evidence=f"{action.reason} (message {message.wa_message_id or message.id})",
                                      now=now, message_id=message.id)
                elif action.type == "flag":
                    await _needs_human(db, conversation, action.reason, now, cfg=cfg,
                                       question=message.body or f"[{message.kind}]", code=action.code,
                                       message_id=message.id)
                    report.flagged += 1
                else:
                    report.queued += await _queue_fixed(db, action, cfg=msg_cfg, conversation=conversation,
                                                        contact=contact, reply_to_id=message.id, now=now,
                                                        report=report)
            if needs_ai is not None:
                message.status = INBOUND_AWAITING_AI
                message.payload = {**payload, "ai": {
                    "instructions": needs_ai.instructions, "fold_in_welcome": needs_ai.fold_in_welcome,
                }}
            else:
                message.status = INBOUND_PROCESSED
                message.processed_at = now
            report.handled += 1
            handled_at = incoming.received_at
            if conversation.last_processed_inbound_at is None or handled_at > conversation.last_processed_inbound_at:
                conversation.last_processed_inbound_at = handled_at
            state = replace(state, last_handled_at=conversation.last_processed_inbound_at,
                            handled_before=state.handled_before + 1)
        conversation.updated_at = now
        await db.commit()


async def _lead_step(db, message, conversation, contact, agent, cfg: SalesConfig, state: ChatState,
                     now: datetime) -> None:
    """
    The lead this customer message belongs to, under the chat lock.

    A customer who writes opens a lead (or joins their open one). Not for a
    reaction, nor for STOP itself, nor for an opted-out customer writing in:
    that is support, and the owner can still open a lead by hand. A chat from
    before phase 4 is first given its lead from its old captured details.
    """
    if message.kind == "reaction":
        return
    received = message.received_at or now
    if conversation.lead_id is None and (conversation.captured_details or conversation.open_questions):
        await leads.backfill_conversation(db, conversation, cfg, now)
    opening = (_active(agent) and not state.opted_out
               and not (message.kind == "text" and is_stop(message.body, cfg.extra_stop_words)))
    lead = (await leads.ensure_lead(db, conversation, contact, cfg, received, message_id=message.id)
            if opening else await leads.current_lead(db, conversation))
    if lead is None:
        return
    leads.note_interaction(lead, received)
    if conversation.campaign_id is not None:
        leads.note_campaign(db, lead, conversation.campaign_id, now, message_id=message.id)


async def _campaign_step(db, message, payload, conversation, contact, state: ChatState, known, labels,
                         gap: timedelta, now: datetime):
    """
    Campaigns for one customer message, under the chat lock.

    Returns (is this a new entry through a live campaign, the live campaign
    context the reply should use or None, the pre-filled text that counts as
    a plain greeting). An old poster's unchanged message is still a greeting:
    it gets the ordinary welcome, not an AI trying to answer "I saw your
    offer" about an offer that has ended.

      - An ad referral or one of THIS business's codes is written down as a
        touch, once per message, with the campaign's state when she wrote.
      - A live campaign becomes the visit's campaign. A repeat of the same
        code in the same visit is recorded but is not a new enquiry.
      - No campaign and a long silence: the old visit's campaign is dropped.
      - The customer's first-ever message sets how they were acquired, once.
      - Every customer message is stamped with the visit's campaign.
    """
    received = message.received_at or now
    new_by_gap = (state.handled_before == 0 or state.last_handled_at is None
                  or received - state.last_handled_at >= gap)
    detection = campaigns.detect(known, message.body, payload.get("referral"))
    entry = False

    if detection.unknown_code:
        message.payload = {**payload, "unknown_campaign_code": detection.unknown_code}
    touch = None
    if detection.campaign is not None:
        c = detection.campaign
        st = campaigns.state(c, received)
        same_visit = conversation.campaign_id == c.id and not new_by_gap
        touch = await campaigns.record_touch(
            db, agent_id=conversation.agent_id, conversation=conversation, contact_id=contact.id,
            message_id=message.id, detection=detection, campaign_state=st,
            counts_as_enquiry=st == campaigns.LIVE and not same_visit,
            contact_was_new=state.handled_before == 0, at=received,
        )
        if touch is not None and st == campaigns.LIVE:
            entry = touch.counts_as_enquiry
            conversation.campaign_id = c.id
            if entry:
                conversation.campaign_entered_at = received
    if not (touch is not None and touch.campaign_state == campaigns.LIVE) and new_by_gap:
        conversation.campaign_id = None
        conversation.campaign_entered_at = None

    if contact.acquisition_source is None and state.handled_before == 0:
        # Where she came from the first time she ever wrote. A later campaign
        # never replaces it; the touches keep the later history.
        contact.acquisition_source = "campaign" if touch is not None else "direct"
        contact.acquisition_campaign_id = touch.campaign_id if touch is not None else None
        contact.acquired_at = received

    ctx = await campaigns.context_for(db, conversation.agent_id, conversation.campaign_id, now,
                                      objective_labels=labels)
    if ctx is None and conversation.campaign_id is not None:
        # The visit's campaign ended, was paused or archived since: the chat
        # carries on with the default assistant, without its offers.
        conversation.campaign_id = None
        conversation.campaign_entered_at = None
        entry = False
    message.campaign_id = conversation.campaign_id
    if ctx is not None:
        prefilled = (ctx.prefilled,)
    elif detection.campaign is not None:
        prefilled = (campaigns.prefilled_text(detection.campaign),)
    else:
        prefilled = ()
    return entry, ctx, prefilled


async def _awaiting(db, conversation_id, *, lock: bool = False) -> list[SalesMessage]:
    q = (select(SalesMessage)
         .where(SalesMessage.conversation_id == conversation_id, SalesMessage.direction == "in",
                SalesMessage.status == INBOUND_AWAITING_AI)
         .order_by(SalesMessage.received_at, SalesMessage.created_at))
    if lock:
        q = q.with_for_update()
    return list((await db.execute(q)).scalars().all())


def _all_seen(effects) -> dict[str, dict]:
    # A close match the AI mentions has a price too, so it is re-checked as well.
    return {**effects.also_seen, **effects.offerings}


async def _stale_facts(db, agent_id, offerings: dict[str, dict], now, campaign=None) -> list[str]:
    """Items whose price or availability changed since the AI looked them up."""
    if not offerings:
        return []
    offers = await catalog.live_offers(db, agent_id, campaign)
    changed = []
    for oid, fact in offerings.items():
        o = await catalog.get_offering(db, agent_id, oid)
        if o is None:
            changed.append(fact.get("name") or oid)
            continue
        current = catalog.offering_fact(o, catalog.quote_for(o, offers, now, int(fact.get("quantity") or 1)))
        for key in ("final_price", "original_price", "availability", "total", "price"):
            if key in fact and str(fact.get(key)) != str(current.get(key)):
                changed.append(fact.get("name") or oid)
                break
    return changed


async def _answer_with_ai(session_factory, conversation_id, *, redis, llm, now, report) -> bool:
    # ---- 3. think, with no lock held
    async with session_factory() as db:
        waiting = await _awaiting(db, conversation_id)
        if not waiting:
            return False
        conversation = await db.get(SalesConversation, conversation_id)
        agent_id = conversation.agent_id
        contact = await db.get(SalesContact, conversation.contact_id)
        settings_row = await db.get(SalesSettings, agent_id)
        cfg = read_config(settings_row.config if settings_row else None)
        waiting_ids = [m.id for m in waiting]
        if max(m.attempts for m in waiting) >= MAX_TRIES:
            await db.rollback()
            await _give_up_on(session_factory, conversation_id, waiting_ids, now=now, report=report)
            return False
        # Counted, and saved, before the AI is asked: if anything below
        # crashes, the count is still there for the next try.
        await db.execute(update(SalesMessage).where(SalesMessage.id.in_(waiting_ids))
                         .values(attempts=SalesMessage.attempts + 1, updated_at=now))
        await db.commit()
        anchor_id = waiting[-1].id
        customer_texts = [m.body or "" for m in waiting]
        hints = [(m.payload or {}).get("ai") or {} for m in waiting]
        extra = " ".join(dict.fromkeys(h["instructions"] for h in hints if h.get("instructions"))) or None
        fold = any(h.get("fold_in_welcome") for h in hints)

        replies_today = (
            await db.execute(
                select(func.count()).select_from(SalesMessage).where(
                    SalesMessage.conversation_id == conversation_id, SalesMessage.direction == "out",
                    # An answer that failed the check still cost an AI run, so
                    # it counts too; the "limit reached" message does not.
                    SalesMessage.dedupe_key.like("ai:%"), SalesMessage.created_at > now - timedelta(hours=24))
            )
        ).scalar_one()

        result = None
        agent = await db.get(Agent, agent_id)
        # No reply could be sent (assistant off, a person has the chat, or
        # the customer opted out): do not pay for an AI run. Step 4 marks the
        # messages handled.
        suppressed = not _active(agent) or conversation.mode != "ai" or contact.opted_out_at is not None
        over_cap = replies_today >= cfg.max_ai_replies_per_day
        ctx = await campaigns.context_for(db, agent_id, conversation.campaign_id,
                                          max(now, datetime.now(timezone.utc)),
                                          objective_labels=cfg.objective_labels())
        if not over_cap and not suppressed:
            context, report.context_source = await memory.load_context(db, redis, agent_id, conversation_id)
            tools = SalesTools(db, agent_id=agent_id, cfg=cfg, now=now, campaign=ctx,
                               customer_texts=customer_texts)
            report.ai_runs += 1
            result = await run_turn(llm=llm or get_llm(), tools=tools, cfg=cfg, context=context,
                                    customer_name=contact.profile_name, customer_texts=customer_texts,
                                    extra_instructions=extra, fold_in_welcome=fold, campaign=ctx)
            if result.text:
                # Check before locking, too, so a stale price costs one more AI
                # run instead of a held lock.
                # The campaign as it is NOW: one that ended while the AI was
                # thinking no longer gives its discount, so the AI runs again.
                again = max(now, datetime.now(timezone.utc))
                ctx_again = await campaigns.context_for(db, agent_id, conversation.campaign_id, again,
                                                        objective_labels=cfg.objective_labels())
                changed = await _stale_facts(db, agent_id, _all_seen(result.effects), again, ctx_again)
                if changed and report.ai_runs < 2:
                    logger.info("sales_ai_prices_changed_rerun", items=changed)
                    return True
        await db.rollback()

    # ---- 4. record, if the world has not moved on
    async with session_factory() as db:
        conversation, contact, agent, cfg = await _lock_chat(db, conversation_id)
        still = [m for m in await _awaiting(db, conversation_id, lock=True) if m.id in set(waiting_ids)]
        if len(still) != len(waiting_ids):
            await db.rollback()
            return False  # another worker answered these
        newer = (
            await db.execute(
                select(func.count()).select_from(SalesMessage).where(
                    SalesMessage.conversation_id == conversation_id, SalesMessage.direction == "in",
                    SalesMessage.status.in_((INBOUND_PENDING, INBOUND_PROCESSING)))
            )
        ).scalar_one()
        if newer and report.discarded_stale < MAX_PASSES - 1:
            # She wrote again while the AI was thinking. This answer would
            # already be out of date; answer everything together instead.
            report.discarded_stale += 1
            await db.rollback()
            return True

        def done():
            for m in still:
                m.status = INBOUND_PROCESSED
                m.processed_at = now

        if not _active(agent) or conversation.mode != "ai" or contact.opted_out_at is not None:
            done()
            await db.commit()
            return False
        if suppressed:
            # Replies were off when this pass started and are on again now
            # (the owner resumed the AI): think again rather than send nothing.
            await db.rollback()
            return True

        common = dict(agent_id=agent.id, conversation_id=conversation_id, reply_to_id=anchor_id)
        question = " / ".join(t for t in customer_texts if t)[:500] or "(a button tap)"

        async def ask_owner(reason: str, code: str, asked: str | None = None):
            await _needs_human(db, conversation, reason, now, cfg=cfg, question=asked or question, code=code,
                               message_id=anchor_id)
            report.flagged += 1
            report.escalated = True

        lead = await leads.current_lead(db, conversation)

        def keep_what_she_said(effects):
            # What the customer told us is true whether or not this reply is
            # sent: it goes into the lead, checked against the field types.
            if lead is None:
                return
            if effects.captured:
                leads.apply_details(db, lead, cfg, effects.captured, source=effects.captured_source,
                                    actor=leads.AI, now=now, message_id=anchor_id)
            if effects.focused:
                leads.note_interest(db, lead, list(effects.focused), effects.focused, now, message_id=anchor_id)

        # The campaign and prices as they are NOW, not when the AI started:
        # a campaign that ended while it was thinking must not have its
        # discount sent.
        check_at = max(now, datetime.now(timezone.utc))
        ctx_now = await campaigns.context_for(db, agent.id, conversation.campaign_id, check_at,
                                              objective_labels=cfg.objective_labels())
        changed = (await _stale_facts(db, agent.id, _all_seen(result.effects), check_at, ctx_now)
                   if result and result.text else [])
        if ctx_now is None and conversation.campaign_id is not None:
            conversation.campaign_id = None  # it ended, was paused or archived meanwhile
            conversation.campaign_entered_at = None
        if result is None:
            await queue_text(db, body=render(cfg.fallback_message, business_name=cfg.business.name,
                                             customer_name=contact.profile_name),
                             sender="system", dedupe_key=f"cap:{anchor_id}", now=report.tick(now), **common)
            report.queued += 1
            await ask_owner(f"Reached the limit of {cfg.max_ai_replies_per_day} AI replies in 24 hours.",
                            "ai_unavailable")
        elif result.text and not changed:
            effects = result.effects
            mentioned = [f for f in effects.also_seen.values() if mentions(result.text, f.get("name") or "")]
            facts = {"offerings": [*effects.offerings.values(), *mentioned],
                     "knowledge": [k.get("title") for k in effects.knowledge]}
            if await queue_message(db, wire={"type": "text", "text": {"preview_url": False, "body": result.text}},
                                   kind="text", body=result.text, sender="ai", dedupe_key=f"ai:{anchor_id}",
                                   record={"facts": facts}, now=report.tick(now), **common):
                report.queued += 1
                report.ai_replied = True
            for n, media_id in enumerate(effects.media_ids):
                media = await media_of(db, agent.id, media_id)
                if media is None:
                    continue
                wire, kind, record = media_wire(media)
                if await queue_message(db, wire=wire, kind=kind, body=None, sender="ai",
                                       dedupe_key=f"ai-media:{anchor_id}:{n}", record=record,
                                       now=report.tick(now), **common):
                    report.queued += 1
            keep_what_she_said(effects)
            if effects.escalation:
                wants_person = "person" in (effects.escalation.get("reason") or "").casefold()
                await ask_owner(effects.escalation.get("reason") or "The assistant did not have the answer.",
                                "asked_for_person" if wants_person else "no_answer",
                                effects.escalation["question"])
        else:
            # The reply is not sent, but what the customer told us is still
            # true, and checked: keep it.
            keep_what_she_said(result.effects)
            code = "prices_changed" if changed else ("ai_unavailable" if result.error else "unverified_reply")
            if changed:
                reason = "Prices changed while the assistant was answering: " + ", ".join(changed)
            elif result.error:
                reason = result.error
            else:
                why = "; ".join(result.guard.unsupported[:3]) if result.guard else ""
                reason = ("The assistant's reply had claims it could not verify, so it was not sent"
                          + (f" ({why})." if why else "."))
            await queue_text(db, body=render(cfg.escalation_message if not result.error else cfg.fallback_message,
                                             business_name=cfg.business.name, customer_name=contact.profile_name),
                             sender="system", dedupe_key=f"ai:{anchor_id}", now=report.tick(now), **common)
            report.queued += 1
            await ask_owner(reason, code)
        done()
        conversation.updated_at = now
        await db.commit()
    return False


async def has_pending(session_factory, conversation_id) -> bool:
    async with session_factory() as db:
        return bool(
            (
                await db.execute(
                    select(func.count()).select_from(SalesMessage).where(
                        SalesMessage.conversation_id == conversation_id,
                        SalesMessage.direction == "in",
                        SalesMessage.status == INBOUND_PENDING,
                    )
                )
            ).scalar_one()
        )


async def sweep(session_factory, *, now=None) -> list:
    """
    Conversations that need a worker even though nobody rang the doorbell.

      - customer messages still `pending` after a short grace (a lost push)
      - customer messages stuck in `processing` (a crashed worker) → back to
        `pending` first
      - customer messages left `awaiting_ai` (a worker died while the AI was
        thinking)
      - replies `queued` whose retry time has come
    """
    now = now or datetime.now(timezone.utc)
    async with session_factory() as db:
        await db.execute(
            update(SalesMessage)
            .where(SalesMessage.direction == "in", SalesMessage.status == INBOUND_PROCESSING,
                   SalesMessage.processing_started_at < now - STUCK_PROCESSING)
            .values(status=INBOUND_PENDING, updated_at=now)
        )
        await db.commit()
        rows = (
            await db.execute(
                select(SalesMessage.conversation_id)
                .where(
                    ((SalesMessage.direction == "in") & (SalesMessage.status == INBOUND_PENDING)
                     & (SalesMessage.created_at < now - PENDING_GRACE))
                    | ((SalesMessage.direction == "in") & (SalesMessage.status == INBOUND_AWAITING_AI)
                       & (SalesMessage.updated_at < now - STUCK_AWAITING_AI))
                    | ((SalesMessage.direction == "out") & (SalesMessage.status == OUT_QUEUED)
                       & ((SalesMessage.next_attempt_at.is_(None)) | (SalesMessage.next_attempt_at <= now)))
                )
                .distinct()
                .limit(500)
            )
        ).scalars().all()
    return list(rows)
