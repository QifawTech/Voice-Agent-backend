"""
Sales Assistant — every reply is written down before it is sent.

The problem: a crash at the wrong moment
----------------------------------------
The worker asks Meta to send "Vanakkam, welcome to Kanchi Silks". Meta sends
it. Before the worker writes "sent" into the database, the container is
restarted. When it comes back, a careless design either sends the welcome
again (Priya gets two) or forgets it (a real failure is never retried). A
database lock cannot help, because the uncertain part happened at Meta.

The approach: a message's status says exactly how far it got
------------------------------------------------------------
    queued      written down, not yet sent             → safe to send
    sending     we started the request to Meta         → NOT safe to resend
    sent        Meta answered with its message id      → done
    failed      Meta refused it with a clear reason    → retried only if Meta
                                                         said "try later"
    uncertain   a `sending` that never got an answer   → never resent; shown to
                                                         the owner; settled by
                                                         Meta's status webhook

`queued → sending` is a conditional UPDATE committed BEFORE the network call,
so two workers can never both send the same row: only one UPDATE matches.
Every send carries our row id in `biz_opaque_callback_data`, and Meta echoes
it on each delivery report, so an `uncertain` row is usually settled seconds
later by inbound.apply_status().

When in doubt, we do not send again. For a sales chat a missing welcome is a
small cost; a doubled one looks broken.

Two more rules live here because every send passes through:

  - The 24-hour window. A free-form reply is only allowed within 24 hours of
    the customer's last message. Measured from THEIR last message, never ours.
    Outside it, the row fails with a reason instead of being sent; approved
    templates for that case arrive in phase 5.
  - The simulator. A simulated chat is always sent with RecordingSender,
    whatever sender the caller passed. It cannot reach Meta.
  - Photos and PDFs. A queued message names its file by our own id. Just
    before sending, the file is uploaded to Meta (once; the id is reused for
    29 days) and Meta's id is put in its place.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import selectinload

from app.logger import get_logger
from app.models.agent import Agent
from app.models.sales import (
    OUT_CANCELLED,
    OUT_FAILED,
    OUT_QUEUED,
    OUT_SENDING,
    OUT_SENT,
    OUT_UNCERTAIN,
    SalesConversation,
    SalesMessage,
)
from app.services.channel_settings import Resolved, _agent_row, resolve
from app.services.sales.sender import (
    SIMULATOR_WHATSAPP,
    RecordingSender,
    Sender,
    SendOutcome,
)

logger = get_logger(__name__)

SERVICE_WINDOW = timedelta(hours=24)
MAX_ATTEMPTS = 3
# A `sending` row older than this got no answer we recorded: it becomes
# `uncertain`, never `queued`.
STALE_SENDING = timedelta(minutes=5)


def _backoff(attempt: int) -> timedelta:
    return timedelta(seconds=30 * (2 ** max(attempt - 1, 0)))


# Automatic senders. When the owner has taken a chat over, a reply from one of
# these that is still waiting is withdrawn, not sent. STOP and START
# confirmations are the exception: the customer is owed that answer.
AUTOMATIC_SENDERS = ("ai", "rule", "system")
REQUIRED_ACKS = ("stop:", "start:")


def is_required_ack(message) -> bool:
    return (message.dedupe_key or "").startswith(REQUIRED_ACKS)


def window_open(last_inbound_at: datetime | None, now: datetime) -> bool:
    """Whether a free-form message may be sent right now."""
    return last_inbound_at is not None and now - last_inbound_at < SERVICE_WINDOW


def own_whatsapp(agent) -> Resolved:
    """
    The business's own WhatsApp details. Never the platform's.

    A sales reply must come from the number the customer wrote to. Falling
    back to the platform's shared number would answer Priya from a stranger.
    """
    if _agent_row(agent, "whatsapp") is None:
        return Resolved(None, "Connect this business's own WhatsApp number in Channel config.")
    return resolve("whatsapp", agent)


async def queue_message(
    db,
    *,
    agent_id,
    conversation_id,
    wire: dict,
    kind: str,
    body: str | None,
    sender: str,
    dedupe_key: str,
    record: dict | None = None,
    reply_to_id=None,
    now: datetime,
) -> uuid.UUID | None:
    """
    Write a reply down. Returns its id, or None if it was already written.

    The dedupe key says why this message exists ("welcome:<inbound id>"). If
    the same customer message is handled twice after a crash, the second
    insert finds the key taken and does nothing.

    `wire` is what Meta will receive (media by our own "media_ref"); `record`
    is what the chat history and the AI's memory show about it (which saved
    message, which buttons, which file).
    """
    return (
        await db.execute(
            pg_insert(SalesMessage)
            .values(
                id=uuid.uuid4(), agent_id=agent_id, conversation_id=conversation_id,
                direction="out", sender=sender, kind=kind, body=body,
                payload={"wire": wire, **(record or {})},
                status=OUT_QUEUED, dedupe_key=dedupe_key, reply_to_id=reply_to_id,
                attempts=0, created_at=now, updated_at=now,
            )
            .on_conflict_do_nothing(constraint="uq_sales_messages_dedupe")
            .returning(SalesMessage.id)
        )
    ).scalar_one_or_none()


async def queue_text(
    db, *, agent_id, conversation_id, body: str, sender: str, dedupe_key: str,
    reply_to_id=None, now: datetime, record: dict | None = None,
) -> uuid.UUID | None:
    return await queue_message(
        db, agent_id=agent_id, conversation_id=conversation_id,
        wire={"type": "text", "text": {"preview_url": False, "body": body}},
        kind="text", body=body, sender=sender, dedupe_key=dedupe_key, record=record,
        reply_to_id=reply_to_id, now=now,
    )


# ---------------------------------------------------------------- media

# Meta keeps an uploaded file for 30 days. Re-upload a day early.
META_MEDIA_LIFETIME = timedelta(days=29)


def _media_refs(wire: dict) -> list[tuple[dict, str]]:
    """Every {"media_ref": ...} part in a wire message, with its holder."""
    found = []
    for part in (wire.get("image"), wire.get("document")):
        if isinstance(part, dict) and part.get("media_ref"):
            found.append((part, part["media_ref"]))
    header = (wire.get("interactive") or {}).get("header") or {}
    for key in ("image", "document"):
        part = header.get(key)
        if isinstance(part, dict) and part.get("media_ref"):
            found.append((part, part["media_ref"]))
    # A template's media header (phase 5).
    for component in (wire.get("template") or {}).get("components") or []:
        if component.get("type") != "header":
            continue
        for param in component.get("parameters") or []:
            part = param.get(param.get("type") or "")
            if isinstance(part, dict) and part.get("media_ref"):
                found.append((part, part["media_ref"]))
    return found


async def _resolve_media(db, *, agent_id, wire: dict, wa, sender, simulated: bool, now: datetime):
    """
    Swap our media ids for Meta's. Returns (wire, error, retryable).

    The cached Meta id is used while fresh and for the same business number.
    A simulated chat's fake upload is never cached, so it cannot leak into a
    real send.
    """
    import copy

    from app.models.sales import SalesMedia
    from app.services.sales.storage import get_storage

    wire = copy.deepcopy(wire)
    for part, ref in _media_refs(wire):
        media = (
            await db.execute(
                select(SalesMedia).where(SalesMedia.id == uuid.UUID(ref), SalesMedia.agent_id == agent_id)
            )
        ).scalar_one_or_none()
        if media is None:
            return wire, "That photo or PDF has been deleted.", False
        fresh = (
            not simulated
            and media.meta_media_id
            and media.meta_phone_number_id == wa.phone_number_id
            and media.meta_media_expires_at
            and media.meta_media_expires_at > now
        )
        if fresh:
            media_id = media.meta_media_id
        else:
            try:
                data = await get_storage().get(media.storage_key)
            except Exception as exc:  # noqa: BLE001
                return wire, f"The file could not be read from storage ({type(exc).__name__}).", True
            up = await sender.upload_media(wa=wa, data=data, mime_type=media.mime_type,
                                           filename=media.filename)
            if not up.ok:
                return wire, up.error, up.retryable
            media_id = up.media_id
            if not simulated:
                media.meta_media_id = media_id
                media.meta_phone_number_id = wa.phone_number_id
                media.meta_media_expires_at = now + META_MEDIA_LIFETIME
        part.pop("media_ref", None)
        part["id"] = media_id
    return wire, None, False


async def deliver_conversation(session_factory, conversation_id, *, sender: Sender, now=None) -> list[str]:
    """Send every queued reply in one chat that is due, oldest first."""
    now = now or datetime.now(timezone.utc)
    async with session_factory() as db:
        ids = (
            await db.execute(
                select(SalesMessage.id)
                .where(
                    SalesMessage.conversation_id == conversation_id,
                    SalesMessage.direction == "out",
                    SalesMessage.status == OUT_QUEUED,
                    (SalesMessage.next_attempt_at.is_(None)) | (SalesMessage.next_attempt_at <= now),
                )
                .order_by(SalesMessage.created_at)
            )
        ).scalars().all()
    results = []
    for message_id in ids:
        results.append(await deliver_one(session_factory, message_id, sender=sender, now=now))
    return results


async def deliver_one(session_factory, message_id, *, sender: Sender, now=None) -> str:
    """Send one queued reply. Returns its new status. Never raises."""
    now = now or datetime.now(timezone.utc)

    # ---- step 1: claim it, and commit the claim BEFORE touching the network
    async with session_factory() as db:
        where = (await db.execute(select(SalesMessage.conversation_id, SalesMessage.agent_id)
                                  .where(SalesMessage.id == message_id))).one_or_none()
        if where is None:
            await db.rollback()
            return "not_queued"
        # Lock the chat FIRST, then the reply: the same order as a takeover
        # (chat, then its waiting replies). Locking in the opposite order let a
        # takeover and a send each hold what the other needed (a deadlock), and
        # the database then killed one of them. A shared lock: sends to one chat
        # do not wait for each other, but a takeover is either fully before
        # this check or fully after it. Never half-seen.
        conversation = (
            await db.execute(
                select(SalesConversation)
                .options(selectinload(SalesConversation.contact))
                .where(SalesConversation.id == where.conversation_id,
                       SalesConversation.agent_id == where.agent_id)
                .with_for_update(of=SalesConversation, read=True)
            )
        ).scalar_one()
        claimed = (
            await db.execute(
                update(SalesMessage)
                .where(SalesMessage.id == message_id, SalesMessage.status == OUT_QUEUED)
                .values(status=OUT_SENDING, sending_started_at=now,
                        attempts=SalesMessage.attempts + 1, updated_at=now)
                .returning(SalesMessage.attempts)
            )
        ).scalar_one_or_none()
        if claimed is None:
            await db.rollback()
            return "not_queued"  # another worker has it, or it is already done

        message = await db.get(SalesMessage, message_id)
        agent = (
            await db.execute(select(Agent).where(Agent.id == message.agent_id))
        ).scalar_one()
        contact = conversation.contact

        simulated = conversation.is_simulated or contact.is_simulated or contact.wa_id.startswith("sim-")
        refusal = None
        wa = None
        automation_ref = (message.payload or {}).get("automation")
        if (conversation.mode == "human" and message.sender in AUTOMATIC_SENDERS
                and not is_required_ack(message)):
            # Taken over after this was written down, before it was sent.
            message.status = OUT_CANCELLED
            message.error_code, message.error = "taken_over", "The owner took this chat over before it was sent."
            from app.services.sales import automation as automation_mod

            await automation_mod.stop_item(db, automation_ref, message_id, "owner_took_over",
                                           automation_mod.REASONS["owner_took_over"], now)
            await db.commit()
            logger.info("sales_reply_withdrawn", message_id=str(message_id))
            return OUT_CANCELLED
        if automation_ref:
            # A follow-up or broadcast message: everything is checked once
            # more, now, under the chat lock (phase 5). Whatever changed since
            # it was queued (a STOP, a reply, a won lead) stops it here.
            from app.services.sales import automation as automation_mod

            stop = await automation_mod.recheck_at_send(db, message, conversation, contact, now)
            if stop is not None and stop.action == "defer":
                # Right message, wrong moment (quiet hours, say). It goes back
                # to waiting. Nothing was sent, so this is not an attempt.
                message.status = OUT_QUEUED
                message.next_attempt_at = stop.defer_until
                message.attempts = claimed - 1
                message.sending_started_at = None
                await db.commit()
                logger.info("sales_automation_deferred_at_send", message_id=str(message_id), code=stop.code,
                            until=stop.defer_until.isoformat())
                return OUT_QUEUED
            if stop is not None:
                message.status = OUT_CANCELLED
                message.error_code, message.error = stop.code[:40], stop.reason
                await automation_mod.stop_item(db, automation_ref, message_id, stop.code, stop.reason, now)
                await db.commit()
                logger.info("sales_automation_stopped_at_send", message_id=str(message_id), code=stop.code)
                return OUT_CANCELLED
        is_template = ((message.payload or {}).get("wire") or {}).get("type") == "template"
        if not is_template and not window_open(conversation.last_inbound_at, now):
            refusal = ("window_closed",
                       "More than 24 hours since the customer last wrote, so only an "
                       "approved template may be sent.")
        elif simulated:
            wa = SIMULATOR_WHATSAPP
        else:
            resolved = own_whatsapp(agent)
            if not resolved.ready:
                refusal = ("not_connected", resolved.reason)
            else:
                wa = resolved.settings

        if refusal:
            message.status = OUT_FAILED
            message.failed_at = now
            message.error_code, message.error = refusal
            if automation_ref:
                from app.services.sales import automation as automation_mod

                await automation_mod.sync_from_message(db, automation_ref, message_id, OUT_FAILED, now,
                                                       code=refusal[0], reason=refusal[1])
            await db.commit()
            logger.info("sales_reply_not_sent", message_id=str(message_id), reason=refusal[0])
            return OUT_FAILED

        wire = (message.payload or {}).get("wire") or {}
        to = contact.wa_id
        conversation_id = conversation.id
        agent_id = agent.id
        attempts = claimed
        await db.commit()

    # ---- step 2: the network call. Simulated chats can only ever use the recorder.
    actual = RecordingSender() if simulated and not isinstance(sender, RecordingSender) else sender
    outcome = None
    if _media_refs(wire):
        # Uploading the file is not sending the message: if it fails, the
        # customer has received nothing, so trying again later is safe.
        async with session_factory() as db:
            wire, media_error, media_retry = await _resolve_media(
                db, agent_id=agent_id, wire=wire, wa=wa, sender=actual, simulated=simulated, now=now
            )
            await db.commit()
        if media_error:
            outcome = SendOutcome("failed", error_code="media", error=media_error, retryable=media_retry)
    if outcome is None:
        try:
            outcome = await actual.send(wa=wa, to=to, message=wire, callback_data=str(message_id))
        except Exception as exc:  # noqa: BLE001 — a sender that raises has told us nothing
            outcome = SendOutcome("uncertain", error_code="sender_error", error=type(exc).__name__)

    # ---- step 3: write down what we learned
    async with session_factory() as db:
        values: dict = {"updated_at": now}
        if outcome.result == "sent":
            values.update(status=OUT_SENT, wa_message_id=outcome.wa_message_id,
                          sent_at=now, error_code=None, error=None)
            new_status = OUT_SENT
        elif outcome.result == "failed" and outcome.retryable and attempts < MAX_ATTEMPTS:
            values.update(status=OUT_QUEUED, next_attempt_at=now + _backoff(attempts),
                          error_code=outcome.error_code, error=outcome.error)
            new_status = OUT_QUEUED
        elif outcome.result == "failed":
            values.update(status=OUT_FAILED, failed_at=now,
                          error_code=outcome.error_code, error=outcome.error)
            new_status = OUT_FAILED
        else:
            values.update(status=OUT_UNCERTAIN, error_code=outcome.error_code, error=outcome.error)
            new_status = OUT_UNCERTAIN

        # Only from `sending`: if Meta's status webhook already moved the row
        # on (it can arrive before this answer), that report wins.
        changed = (
            await db.execute(
                update(SalesMessage)
                .where(SalesMessage.id == message_id, SalesMessage.status == OUT_SENDING)
                .values(**values)
                .returning(SalesMessage.id)
            )
        ).scalar_one_or_none()
        if changed is None and outcome.wa_message_id:
            await db.execute(
                update(SalesMessage)
                .where(SalesMessage.id == message_id, SalesMessage.wa_message_id.is_(None))
                .values(wa_message_id=outcome.wa_message_id)
            )
        if outcome.result == "sent":
            await db.execute(
                update(SalesConversation)
                .where(SalesConversation.id == conversation_id)
                .values(last_outbound_at=now, updated_at=now)
            )
        if automation_ref:
            from app.services.sales import automation as automation_mod

            final = (await db.execute(select(SalesMessage.status, SalesMessage.error_code, SalesMessage.error)
                                      .where(SalesMessage.id == message_id))).one()
            await automation_mod.sync_from_message(db, automation_ref, message_id, final.status, now,
                                                   code=final.error_code, reason=final.error)
        await db.commit()

    logger.info("sales_reply_delivery", message_id=str(message_id), status=new_status,
                simulated=simulated, code=outcome.error_code)
    return new_status


async def mark_stale_sending(session_factory, *, now=None) -> int:
    """A `sending` row with no recorded answer becomes `uncertain`. Never `queued`."""
    now = now or datetime.now(timezone.utc)
    async with session_factory() as db:
        result = await db.execute(
            update(SalesMessage)
            .where(SalesMessage.direction == "out", SalesMessage.status == OUT_SENDING,
                   SalesMessage.sending_started_at < now - STALE_SENDING)
            .values(status=OUT_UNCERTAIN, error_code="no_answer_recorded",
                    error="The worker stopped before recording WhatsApp's answer. "
                          "Not resent, to avoid a duplicate.",
                    updated_at=now)
        )
        await db.commit()
        return result.rowcount or 0
