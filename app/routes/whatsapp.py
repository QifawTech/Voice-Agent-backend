"""
Voice Agent Platform — WhatsApp Webhook (phase 4)

The problem: a tap has to reach the server, and nothing else must.

The buttons are the reason WhatsApp is worth having. "Taken" closes tonight's
tablet with one tap, no typing, no login, from a phone held by someone who has
never used this product and never will. But the same URL that accepts that tap
is a public endpoint on the internet, and what it accepts can close somebody's
medicine reminder or stop every reminder they have. So almost all of this file
is about refusing things.

Three refusals, in order:

  1. No signature, no entry. Meta signs every delivery with the app secret.
     An unsigned or wrongly signed body is dropped before it is even parsed.
  2. No app secret configured, no entry. The endpoint refuses everything
     rather than falling back to trusting whatever arrives, which is the
     failure mode where a webhook quietly works in testing and is wide open
     in production.
  3. Nothing understood twice. Meta retries on any non-200, and retries are
     normal rather than exceptional. Every message id is remembered in Redis
     for a day, so a redelivered tap does not snooze a reminder twice.

Why it always answers 200
-------------------------
Once the signature checks out, this endpoint returns 200 whatever happens
inside it. A non-200 makes Meta retry the same payload for hours and, if it
keeps failing, disable the subscription for the whole app — taking every
account's inbound messages down because one reminder row was odd. Failures are
logged and swallowed.
"""

import hashlib
import hmac
import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.logger import get_logger
from app.models.occurrence import TERMINAL_STATUSES, Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.redis_client import get_redis_sync
from app.services.reminder_engine import ReminderEngine
from app.services.whatsapp_templates import is_stop_word, parse_payload

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/webhooks", tags=["WhatsApp"])

# How long a handled message id is remembered. A day is far longer than Meta
# retries for, and short enough that the keys cost nothing.
_SEEN_TTL_SECONDS = 24 * 60 * 60


def _get_engine() -> ReminderEngine:
    return ReminderEngine()


def signature_ok(body: bytes, header: str | None, secret: str) -> bool:
    """
    Whether this body really came from Meta.

    The header is "sha256=" followed by the HMAC of the RAW body. Raw matters:
    re-serialising the parsed JSON changes the bytes and the signature then
    never matches, which is the single most common way this check gets
    "disabled for now" and never re-enabled.

    Compared with compare_digest rather than ==, so the comparison does not
    leak where two signatures first differ.
    """
    if not header or not secret:
        return False
    prefix, _, received = header.partition("=")
    if prefix != "sha256" or not received:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, received)


async def _already_handled(message_id: str) -> bool:
    """
    Whether this exact message has been processed before.

    Redis SET NX is the whole mechanism: the first caller writes the key and
    gets True back, every retry finds it there. If Redis is unreachable the
    answer is "not handled", because dropping a person's only tap is worse
    than acting on it twice — and the actions underneath are idempotent
    anyway: mark_done excludes terminal statuses, and opting out is a flag.
    """
    try:
        redis = get_redis_sync()
        written = await redis.set(
            f"whatsapp:seen:{message_id}", "1", ex=_SEEN_TTL_SECONDS, nx=True
        )
        return not written
    except Exception as exc:  # noqa: BLE001
        logger.warning("whatsapp_idempotency_unavailable", error=str(exc))
        return False


@router.get("/whatsapp", include_in_schema=False)
async def verify_subscription(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
):
    """
    Meta's one-time check that we own this URL.

    It sends a challenge and a token typed into the Meta dashboard; echoing
    the challenge back as plain text completes the subscription. Returns 403
    on a wrong token so a stranger cannot point their own app at this URL.
    """
    settings = get_settings()
    expected = settings.WHATSAPP_VERIFY_TOKEN

    if not expected:
        logger.warning("whatsapp_verify_not_configured")
        return Response(status_code=503)

    if hub_mode == "subscribe" and hmac.compare_digest(
        hub_verify_token, expected
    ):
        logger.info("whatsapp_webhook_verified")
        return Response(content=hub_challenge, media_type="text/plain")

    logger.warning("whatsapp_verify_rejected", mode=hub_mode)
    return Response(status_code=403)


@router.post("/whatsapp", include_in_schema=False)
async def receive(
    request: Request,
    db: AsyncSession = Depends(get_db),
    engine: ReminderEngine = Depends(_get_engine),
):
    """Taps, replies and STOP, arriving from Meta."""
    settings = get_settings()
    raw = await request.body()

    if not settings.whatsapp_webhook_configured:
        logger.warning("whatsapp_webhook_not_configured")
        return Response(status_code=503)

    if not signature_ok(
        raw,
        request.headers.get("X-Hub-Signature-256"),
        settings.WHATSAPP_APP_SECRET,
    ):
        logger.warning("whatsapp_signature_rejected")
        return Response(status_code=403)

    try:
        payload = json.loads(raw)
    except ValueError:
        logger.warning("whatsapp_body_not_json")
        return Response(status_code=200)

    try:
        for message, contact_wa_id in _messages(payload):
            await _handle_one(message, contact_wa_id, db=db, engine=engine)
    except Exception as exc:  # noqa: BLE001 — see module docstring
        logger.error("whatsapp_webhook_error", error=str(exc))

    return Response(status_code=200)


def _messages(payload: dict):
    """
    Walk Meta's nesting and yield the inbound messages.

    The shape is entry[] → changes[] → value.messages[], and a delivery can
    carry several. A payload with no messages at all is normal and common:
    delivery receipts and read receipts arrive on this same webhook as
    `statuses`, and we ignore them, because `sent` here already means "Meta
    took it" and nothing downstream waits for more.
    """
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for message in value.get("messages") or []:
                yield message, message.get("from")


async def _handle_one(
    message: dict,
    wa_id: str | None,
    *,
    db: AsyncSession,
    engine: ReminderEngine,
) -> None:
    """One inbound message: a button tap, a STOP, or something to ignore."""
    message_id = message.get("id")
    if not message_id or await _already_handled(message_id):
        return

    kind = message.get("type")

    if kind == "button":
        await _handle_button(message, db=db, engine=engine)
        return

    if kind == "text":
        text = (message.get("text") or {}).get("body")
        if is_stop_word(text):
            await _handle_stop(wa_id, db=db)
        else:
            # Someone typed a real sentence at a reminder. Nothing here can
            # answer it, and pretending otherwise with an auto-reply is how a
            # service number starts looking like a bot to Meta. Logged so
            # whoever set the reminder up can see it was said.
            logger.info("whatsapp_text_ignored", wa_id=wa_id)
        return

    logger.info("whatsapp_message_ignored", kind=kind)


async def _handle_button(
    message: dict, *, db: AsyncSession, engine: ReminderEngine
) -> None:
    """
    A quick-reply tap. The payload says which reminder and what they meant.

    The payload is trusted only because the signature already proved Meta sent
    it, and Meta only sends back a payload we ourselves attached to a template
    we ourselves sent.
    """
    raw_payload = (message.get("button") or {}).get("payload")
    parsed = parse_payload(raw_payload)
    if parsed is None:
        logger.warning("whatsapp_button_unparseable", payload=raw_payload)
        return

    action, occurrence_id = parsed
    try:
        occurrence_uuid = UUID(occurrence_id)
    except ValueError:
        logger.warning("whatsapp_button_bad_id", payload=raw_payload)
        return

    if action == "done":
        changed = await engine.mark_done(occurrence_uuid, channel="whatsapp")
        logger.info(
            "whatsapp_answer_done",
            occurrence_id=occurrence_id,
            changed=changed,
        )
    elif action == "snooze":
        until = await engine.snooze(occurrence_uuid, channel="whatsapp")
        logger.info(
            "whatsapp_answer_snooze",
            occurrence_id=occurrence_id,
            until=until.isoformat() if until else None,
        )
    elif action == "stop":
        # "Cancel reminder" on the renewal template. It stops this person's
        # reminders exactly as a typed STOP does — a button that said "cancel"
        # and only cancelled one night would be a lie.
        await _opt_out_by_occurrence(occurrence_uuid, db=db)
    else:
        # "paid" and "said_paid" belong to Vasool's invoice template, which
        # has no invoices to act on yet. Logged rather than dropped silently,
        # so phase 5 can see them arriving.
        logger.info(
            "whatsapp_action_not_implemented",
            action=action,
            occurrence_id=occurrence_id,
        )


async def _handle_stop(wa_id: str | None, *, db: AsyncSession) -> None:
    """
    Somebody said stop. Every reminder for them ends, on every channel.

    Matching is on the last ten digits rather than the exact string, because
    the number Meta reports and the number typed into the dashboard rarely
    agree on the country code, the spaces or the leading zero. Ten digits is
    enough to identify an Indian mobile and short enough to survive all three
    spellings.
    """
    if not wa_id:
        return

    tail = "".join(ch for ch in wa_id if ch.isdigit())[-10:]
    if len(tail) < 10:
        logger.warning("whatsapp_stop_unmatched_number")
        return

    result = await db.execute(select(Person).where(Person.opted_out_at.is_(None)))
    people = [
        p
        for p in result.scalars().all()
        if _tail(p.whatsapp) == tail or _tail(p.phone) == tail
    ]

    if not people:
        logger.warning("whatsapp_stop_no_match")
        return

    now = datetime.now(timezone.utc)
    for person in people:
        person.opted_out_at = now
        person.opt_out_reason = "Said STOP on WhatsApp"
        person.updated_at = now
        logger.info("person_opted_out", person_id=str(person.id), via="whatsapp")

    await _cancel_pending_for([p.id for p in people], db=db, now=now)
    await db.commit()


async def _opt_out_by_occurrence(occurrence_id: UUID, *, db: AsyncSession) -> None:
    """Opt out whoever this occurrence belongs to."""
    result = await db.execute(
        select(Person)
        .join(Reminder, Reminder.person_id == Person.id)
        .join(Occurrence, Occurrence.reminder_id == Reminder.id)
        .where(Occurrence.id == occurrence_id)
    )
    person = result.scalars().first()
    if person is None or person.opted_out_at is not None:
        return

    now = datetime.now(timezone.utc)
    person.opted_out_at = now
    person.opt_out_reason = "Tapped Cancel reminder on WhatsApp"
    person.updated_at = now
    await _cancel_pending_for([person.id], db=db, now=now)
    await db.commit()
    logger.info("person_opted_out", person_id=str(person.id), via="whatsapp-button")


async def _cancel_pending_for(person_ids: list, *, db: AsyncSession, now) -> None:
    """
    Close every moment still waiting for someone who has just opted out.

    Without this, opting out is only enforced at send time: the engine checks
    `is_contactable` when an occurrence comes due and cancels it then. Correct,
    but invisible — until each one falls due the dashboard keeps listing
    tonight's and next week's reminders for a person who has said stop, and
    the owner has no way to tell that none of them will ever go out.

    So the flag stops the sending and this stops the pretending. Terminal rows
    are excluded, because a reminder that was already done or already missed
    must not be rewritten into a cancellation after the fact.
    """
    if not person_ids:
        return

    reminder_ids = (
        (
            await db.execute(
                select(Reminder.id).where(Reminder.person_id.in_(person_ids))
            )
        )
        .scalars()
        .all()
    )
    if not reminder_ids:
        return

    result = await db.execute(
        update(Occurrence)
        .where(
            Occurrence.reminder_id.in_(reminder_ids),
            Occurrence.status.not_in(TERMINAL_STATUSES),
        )
        .values(
            status="cancelled",
            outcome_reason="Opted out of reminders.",
            next_attempt_at=None,
            claimed_at=None,
            updated_at=now,
        )
    )
    logger.info("occurrences_cancelled_opt_out", count=result.rowcount or 0)


def _tail(number: str | None) -> str | None:
    """The last ten digits of a number, however it was written down."""
    if not number:
        return None
    digits = "".join(ch for ch in number if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else None
