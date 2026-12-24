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
    SalesMessage,
    SalesSettings,
)
from app.services.sales import catalog, memory
from app.services.sales.ai import get_llm, run_turn
from app.services.sales.config import SalesConfig, read_config, render
from app.services.sales.decision import ChatState, Incoming, TappedButton, decide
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
    context_source: str | None = None
    delivered: list[str] = field(default_factory=list)
    _seq: int = 0

    def tick(self, now: datetime) -> datetime:
        """`now`, a microsecond later for each reply, so replies keep their order."""
        self._seq += 1
        return now + timedelta(microseconds=self._seq)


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
            conversation.needs_attention = True
            conversation.attention_reason = "A button points at a saved message that was deleted."
            return 0
        media = await media_of(db, conversation.agent_id, row.media_id) if row.media_id else None
        wire, kind, record = build_wire(row, media, business_name=cfg.business.name,
                                        customer_name=contact.profile_name)
    elif action.type == "send_media":
        media = await media_of(db, conversation.agent_id, action.media_id)
        if media is None:
            conversation.needs_attention = True
            conversation.attention_reason = "A button points at a photo or PDF that was deleted."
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
                               now=None) -> ProcessReport:
    report = ProcessReport()
    for _ in range(MAX_PASSES):
        again = await _one_pass(session_factory, conversation_id, sender=sender, redis=redis, llm=llm,
                                now=now or datetime.now(timezone.utc), report=report)
        if not again:
            break
    report.delivered = await deliver_conversation(
        session_factory, conversation_id, sender=sender, now=now or datetime.now(timezone.utc)
    )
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
                .values(status=INBOUND_PROCESSING, processing_started_at=now, updated_at=now)
                .returning(SalesMessage.id)
            )
        ).scalars().all()
        await db.commit()

    # ---- 2. decide and record, all or nothing
    if claimed:
        await _decide_claimed(session_factory, conversation_id, claimed, now=now, report=report)

    # ---- 3 and 4. the AI, if anything is waiting for it
    return await _answer_with_ai(session_factory, conversation_id, redis=redis, llm=llm, now=now,
                                 report=report)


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

        for message in messages:
            payload = message.payload or {}
            button_id = payload.get("button_id") or payload.get("button_payload")
            incoming = Incoming(id=str(message.id), kind=message.kind, text=message.body,
                                received_at=message.received_at or now, button_id=button_id)
            tapped = None
            if message.kind in ("button", "interactive") and button_id:
                found = await find_button(db, conversation.agent_id, button_id)
                if found:
                    tapped = TappedButton(found.id, found.title, found.action)
            needs_ai = None
            for action in decide(cfg, state, incoming, tapped):
                if action.type == "ask_ai":
                    needs_ai = action
                elif action.type == "opt_out":
                    contact.opted_out_at = now
                    contact.opt_out_reason = action.reason
                    report.opted_out = True
                    state = replace(state, opted_out=True)
                elif action.type == "flag":
                    conversation.needs_attention = True
                    conversation.attention_reason = action.reason
                    report.flagged += 1
                else:
                    report.queued += await _queue_fixed(db, action, cfg=cfg, conversation=conversation,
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


async def _awaiting(db, conversation_id, *, lock: bool = False) -> list[SalesMessage]:
    q = (select(SalesMessage)
         .where(SalesMessage.conversation_id == conversation_id, SalesMessage.direction == "in",
                SalesMessage.status == INBOUND_AWAITING_AI)
         .order_by(SalesMessage.received_at, SalesMessage.created_at))
    if lock:
        q = q.with_for_update()
    return list((await db.execute(q)).scalars().all())


async def _stale_facts(db, agent_id, offerings: dict[str, dict], now) -> list[str]:
    """Items whose price or availability changed since the AI looked them up."""
    if not offerings:
        return []
    offers = await catalog.live_offers(db, agent_id)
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
        anchor_id = waiting[-1].id
        customer_texts = [m.body or "" for m in waiting]
        hints = [(m.payload or {}).get("ai") or {} for m in waiting]
        extra = " ".join(dict.fromkeys(h["instructions"] for h in hints if h.get("instructions"))) or None
        fold = any(h.get("fold_in_welcome") for h in hints)

        replies_today = (
            await db.execute(
                select(func.count()).select_from(SalesMessage).where(
                    SalesMessage.conversation_id == conversation_id, SalesMessage.direction == "out",
                    SalesMessage.sender == "ai", SalesMessage.created_at > now - timedelta(hours=24))
            )
        ).scalar_one()

        result = None
        over_cap = replies_today >= cfg.max_ai_replies_per_day
        if not over_cap:
            context, report.context_source = await memory.load_context(db, redis, agent_id, conversation_id)
            tools = SalesTools(db, agent_id=agent_id, cfg=cfg, now=now)
            report.ai_runs += 1
            result = await run_turn(llm=llm or get_llm(), tools=tools, cfg=cfg, context=context,
                                    customer_name=contact.profile_name, customer_texts=customer_texts,
                                    extra_instructions=extra, fold_in_welcome=fold)
            if result.text:
                # Check before locking, too, so a stale price costs one more AI
                # run instead of a held lock.
                changed = await _stale_facts(db, agent_id, result.effects.offerings, now)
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

        common = dict(agent_id=agent.id, conversation_id=conversation_id, reply_to_id=anchor_id)
        question = " / ".join(t for t in customer_texts if t)[:500] or "(a button tap)"

        def ask_owner(reason: str):
            conversation.needs_attention = True
            conversation.attention_reason = reason
            conversation.open_questions = [*(conversation.open_questions or []),
                                           {"question": question, "reason": reason, "at": now.isoformat()}][-20:]
            report.flagged += 1
            report.escalated = True

        changed = await _stale_facts(db, agent.id, result.effects.offerings, now) if result and result.text else []
        if result is None:
            await queue_text(db, body=render(cfg.fallback_message, business_name=cfg.business.name,
                                             customer_name=contact.profile_name),
                             sender="system", dedupe_key=f"ai:{anchor_id}", now=report.tick(now), **common)
            report.queued += 1
            ask_owner(f"Reached the limit of {cfg.max_ai_replies_per_day} AI replies in 24 hours.")
        elif result.text and not changed:
            effects = result.effects
            facts = {"offerings": list(effects.offerings.values()),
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
            if effects.captured:
                # Temporary capture, checked against the business's lead fields.
                conversation.captured_details = {**(conversation.captured_details or {}), **effects.captured}
            if effects.escalation:
                question = effects.escalation["question"]
                ask_owner(effects.escalation.get("reason") or "The assistant did not have the answer.")
        else:
            # The reply is not sent, but what the customer told us is still
            # true, and checked: keep it.
            if result.effects.captured:
                conversation.captured_details = {**(conversation.captured_details or {}),
                                                 **result.effects.captured}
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
            ask_owner(reason)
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
