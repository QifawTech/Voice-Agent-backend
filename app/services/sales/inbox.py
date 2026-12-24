"""
Sales Assistant — the owner steps in: take over, reply by hand, resume.

The problem
-----------
Priya is haggling over a bridal saree. The owner wants to answer her
personally. If the assistant keeps replying at the same time, she gets two
voices, and an automatic reply might undercut what the owner just offered.

Take over (per chat; every other chat carries on as before)
    - the chat's mode becomes "human", under the chat's lock;
    - every automatic reply already written down but not yet sent is
      withdrawn (status "cancelled"), except the STOP/START confirmations
      the customer is owed;
    - an AI reply being written at that moment is thrown away when it
      finishes: the worker re-checks the mode under the same lock before
      saving, and the sender checks it again just before sending;
    - the customer's messages keep arriving and are stored as usual.

    One gap cannot be closed: a reply already handed to WhatsApp a moment
    before the takeover cannot be recalled. It shows in the chat.

Reply by hand
    Text, a photo, a PDF, or a saved message (with its buttons), from the
    business's own number, only inside the 24-hour window, recorded with who
    sent it. Replying while the assistant is on takes the chat over first,
    so the two never talk over each other. To a customer who sent STOP:
    plain replies only, never a saved (possibly promotional) message.

Resume
    The mode goes back to "ai". The assistant does not answer straight away;
    it answers the customer's next message, and it reads the owner's
    replies (they are in the chat history it is given), so it does not
    repeat or contradict them.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import lazyload

from app.models.agent import Agent
from app.models.sales import (
    OUT_CANCELLED,
    OUT_QUEUED,
    SalesContact,
    SalesConversation,
    SalesMessage,
    SalesNote,
)
from app.services.sales import leads, memory
from app.services.sales.outbound import (
    AUTOMATIC_SENDERS,
    REQUIRED_ACKS,
    own_whatsapp,
    queue_message,
    window_open,
)
from app.services.sales.saved_messages import build_wire, media_of, media_wire, saved_of
from app.services.sales.config import read_config


class InboxError(ValueError):
    """A request the rules refuse. `code` is stable for the UI; the message says why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


async def lock_chat(db, agent_id, conversation_id) -> tuple[SalesConversation, SalesContact]:
    conversation = (
        await db.execute(
            select(SalesConversation).options(lazyload(SalesConversation.contact))
            .where(SalesConversation.id == conversation_id, SalesConversation.agent_id == agent_id)
            .with_for_update(of=SalesConversation)
        )
    ).scalar_one_or_none()
    if conversation is None:
        raise InboxError("not_found", "No such conversation for this business.")
    contact = await db.get(SalesContact, conversation.contact_id)
    return conversation, contact


async def _withdraw_automatic(db, conversation_id, now: datetime) -> int:
    rows = (
        await db.execute(
            update(SalesMessage)
            .where(SalesMessage.conversation_id == conversation_id, SalesMessage.direction == "out",
                   SalesMessage.status == OUT_QUEUED, SalesMessage.sender.in_(AUTOMATIC_SENDERS),
                   ~SalesMessage.dedupe_key.startswith(REQUIRED_ACKS[0]),
                   ~SalesMessage.dedupe_key.startswith(REQUIRED_ACKS[1]))
            .values(status=OUT_CANCELLED, error_code="taken_over",
                    error="The owner took this chat over before it was sent.", updated_at=now)
            .returning(SalesMessage.id)
        )
    ).scalars().all()
    return len(rows)


async def take_over(db, conversation: SalesConversation, actor: leads.Actor, now: datetime, *, redis=None) -> int:
    """Pause automatic replies in this one chat. Returns how many waiting replies were withdrawn."""
    if conversation.mode == "human" and conversation.taken_over_by is not None:
        return 0
    conversation.mode = "human"
    conversation.taken_over_at = now
    conversation.taken_over_by = actor.user_id
    withdrawn = await _withdraw_automatic(db, conversation.id, now)
    # Phase 5: waiting follow-ups and broadcast messages for this customer are
    # cancelled, and promotions stay paused even after the AI is resumed.
    from app.services.sales import automation

    await automation.on_takeover(db, conversation, now)
    lead = await leads.current_lead(db, conversation)
    if lead is not None:
        leads.activity(db, lead, "taken_over", actor, now, {"withdrawn_replies": withdrawn})
    await memory.forget(redis, conversation.agent_id, conversation.id)
    return withdrawn


async def resume(db, conversation: SalesConversation, actor: leads.Actor, now: datetime) -> None:
    if conversation.mode == "ai":
        raise InboxError("not_taken_over", "The assistant is already answering this chat.")
    conversation.mode = "ai"
    conversation.taken_over_at = None
    conversation.taken_over_by = None
    lead = await leads.current_lead(db, conversation)
    if lead is not None:
        leads.activity(db, lead, "resumed", actor, now, {})


def can_reply(conversation: SalesConversation, contact: SalesContact, agent, now: datetime) -> tuple[bool, str | None, str]:
    """(allowed, refusal code, plain explanation). Shared by the API and the inbox's own checks."""
    if not window_open(conversation.last_inbound_at, now):
        return False, "window_closed", (
            "More than 24 hours have passed since the customer last wrote. WhatsApp only allows an "
            "approved template message now. Choose one under “Send a template”.")
    simulated = conversation.is_simulated or contact.is_simulated or contact.wa_id.startswith("sim-")
    if not simulated and not own_whatsapp(agent).ready:
        return False, "not_connected", "Connect this business's own WhatsApp number in Channel config first."
    return True, None, "You can reply."


async def send_manual(db, conversation: SalesConversation, contact: SalesContact, agent: Agent, *,
                      actor: leads.Actor, kind: str, text: str | None, media_id=None, saved_message_id=None,
                      client_id: str, now: datetime, redis=None) -> tuple[object, bool]:
    """
    Write down one reply from a person. Returns (message id, whether the chat
    was taken over by this). `client_id` makes a double click harmless: the
    same id twice is one message.
    """
    ok, code, why = can_reply(conversation, contact, agent, now)
    if not ok:
        raise InboxError(code, why)
    text = (text or "").strip()
    opted_out = contact.opted_out_at is not None
    settings = None
    if kind == "text":
        if not text:
            raise InboxError("empty", "Write a message first.")
        wire = {"type": "text", "text": {"preview_url": "http" in text, "body": text[:4096]}}
        msg_kind, record, body = "text", {}, text[:4096]
    elif kind == "media":
        media = await media_of(db, conversation.agent_id, media_id)
        if media is None:
            raise InboxError("no_media", "That photo or PDF is not in this business's files.")
        wire, msg_kind, record = media_wire(media, text or None)
        body = text or None
    elif kind == "saved":
        if opted_out:
            raise InboxError("opted_out", "This customer sent STOP, so saved (possibly promotional) messages "
                                          "are not sent to them. Write a plain reply to their question instead.")
        row = await saved_of(db, conversation.agent_id, saved_message_id)
        if row is None:
            raise InboxError("no_saved", "That saved message is not one of this business's.")
        from app.models.sales import SalesSettings

        settings = await db.get(SalesSettings, conversation.agent_id)
        cfg = read_config(settings.config if settings else None)
        media = await media_of(db, conversation.agent_id, row.media_id) if row.media_id else None
        wire, msg_kind, record = build_wire(row, media, business_name=cfg.business.name,
                                            customer_name=contact.profile_name)
        part = wire.get(wire["type"]) or {}
        body = (wire["text"]["body"] if wire["type"] == "text" else
                wire["interactive"]["body"]["text"] if wire["type"] == "interactive" else part.get("caption"))
    else:
        raise InboxError("bad_kind", "Send text, a photo or PDF, or a saved message.")

    took_over = False
    if conversation.mode != "human" or conversation.taken_over_by is None:
        await take_over(db, conversation, actor, now, redis=redis)
        took_over = True
    record = {**record, "sent_by": {"user_id": str(actor.user_id) if actor.user_id else None, "name": actor.name}}
    message_id = await queue_message(
        db, agent_id=conversation.agent_id, conversation_id=conversation.id, wire=wire, kind=msg_kind, body=body,
        sender="human", dedupe_key=f"manual:{client_id[:120]}", record=record, now=now,
    )
    if message_id is None:  # the same click, again
        existing = (
            await db.execute(select(SalesMessage.id).where(SalesMessage.conversation_id == conversation.id,
                                                           SalesMessage.dedupe_key == f"manual:{client_id[:120]}"))
        ).scalar_one()
        return existing, took_over
    conversation.last_outbound_at = now
    lead = await leads.current_lead(db, conversation)
    if lead is not None:
        leads.note_interaction(lead, now)
    return message_id, took_over


def mark_read(conversation: SalesConversation) -> None:
    conversation.unread_count = 0


async def add_note(db, conversation: SalesConversation, actor: leads.Actor, body: str, now: datetime) -> SalesNote:
    body = (body or "").strip()
    if not body:
        raise InboxError("empty", "Write the note first.")
    lead = await leads.current_lead(db, conversation)
    note = SalesNote(agent_id=conversation.agent_id, conversation_id=conversation.id,
                     lead_id=lead.id if lead else None, author_user_id=actor.user_id,
                     author_name=actor.name[:255], body=body[:4000], created_at=now)
    db.add(note)
    if lead is not None:
        leads.activity(db, lead, "note", actor, now, {"body": body[:4000]})
    return note
