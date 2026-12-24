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

Which business a message is for (added for the Sales Assistant)
---------------------------------------------------------------
Every change in a delivery names the business number it is for. Each change
is checked on its own: the agent that saved that number must be the one whose
Meta app signed the delivery (or the platform's app, if the agent has no app
secret of its own). Changes for a sales agent's number go to the Sales
Assistant; everything else goes to the reminder handling below, unchanged.
See services/sales/routing.py.

Why it always answers 200
-------------------------
Once the signature checks out, this endpoint returns 200 whatever happens
inside it — with one exception: a sales customer's message that cannot be
saved gets a 503, so Meta sends it again instead of it being lost. A non-200 makes Meta retry the same payload for hours and, if it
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
from sqlalchemy.orm import joinedload

from app.config import get_settings
from app.database import get_db
from app.logger import get_logger
from app.models.agent import Agent
from app.models.channel_setting import ChannelSetting
from app.models.occurrence import TERMINAL_STATUSES, Occurrence
from app.models.person import Person
from app.models.reminder import Reminder
from app.redis_client import get_redis_sync
from app.services.channel_settings import read_secrets, webhook_secrets
from app.services.reminder_engine import ReminderEngine
from app.services.sales import queue as sales_queue
from app.services.sales.inbound import ingest_change
from app.services.sales.routing import (
    NumberOwner,
    authorize_account_change,
    authorize_change,
    matched_secrets,
    phone_number_id_of,
)
from app.services.tap_replies import friendly_time, send_reply
from app.services.whatsapp_approvals import TEMPLATE_FIELDS, apply_webhook_change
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
    # As bytes: compare_digest refuses text with non-English letters in it, and a
    # stranger's odd header must be a refusal, not a server error.
    return hmac.compare_digest(expected.encode(), received.encode("utf-8", "replace"))


async def _secrets(db: AsyncSession) -> tuple[list[str], list[str]]:
    """
    The platform's verify token and app secret, plus any agent's own.

    An agent that sends from its own WhatsApp number may point its own Meta
    app at this webhook. Meta then signs with that app's secret, not ours.
    """
    rows = (
        await db.execute(
            select(ChannelSetting).where(
                ChannelSetting.channel == "whatsapp",
                ChannelSetting.is_enabled.is_(True),
            )
        )
    ).scalars().all()
    return webhook_secrets(list(rows))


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
    db: AsyncSession = Depends(get_db),
):
    """
    Meta's one-time check that we own this URL.

    It sends a challenge and a token typed into the Meta dashboard; echoing
    the challenge back as plain text completes the subscription. Returns 403
    on a wrong token so a stranger cannot point their own app at this URL.
    """
    verify_tokens, _ = await _secrets(db)

    if not verify_tokens:
        logger.warning("whatsapp_verify_not_configured")
        return Response(status_code=503)

    # Every token is compared, with no early exit, so the time taken does not
    # reveal which one (if any) matched.
    given = hub_verify_token.encode("utf-8", "replace")
    matches = [hmac.compare_digest(given, t.encode()) for t in verify_tokens]
    if hub_mode == "subscribe" and any(matches):
        logger.info("whatsapp_webhook_verified")
        return Response(content=hub_challenge, media_type="text/plain")

    logger.warning("whatsapp_verify_rejected", mode=hub_mode)
    return Response(status_code=403)


async def _number_owners(db: AsyncSession):
    """
    Every agent's saved WhatsApp number, with the app secret it signs with.

    Returns (owners by phone_number_id, every agent app secret, and for each
    secret the WhatsApp Business Account ids saved with it). Deleted agents
    are left out: a deleted business must not receive messages.
    """
    rows = (
        await db.execute(
            select(ChannelSetting, Agent)
            .join(Agent, Agent.id == ChannelSetting.agent_id)
            .where(
                ChannelSetting.channel == "whatsapp",
                ChannelSetting.is_enabled.is_(True),
                Agent.deleted_at.is_(None),
            )
        )
    ).all()
    owners: dict[str, list[NumberOwner]] = {}
    secrets: list[str] = []
    secret_accounts: dict[str, set[str]] = {}
    for row, agent in rows:
        try:
            app_secret = read_secrets(row).get("app_secret") or None
        except ValueError:
            app_secret = None
        if app_secret:
            secrets.append(app_secret)
        pid = row.phone_number_id or (row.config or {}).get("phone_number_id")
        waba = row.business_account_id or (row.config or {}).get("business_account_id")
        if app_secret and waba:
            secret_accounts.setdefault(app_secret, set()).add(str(waba))
        if pid:
            owners.setdefault(str(pid), []).append(
                NumberOwner(
                    agent_id=agent.id, agent_type=agent.type, phone_number_id=str(pid),
                    business_account_id=str(waba) if waba else None, app_secret=app_secret,
                )
            )
    return owners, secrets, secret_accounts


def _split_changes(payload: dict, owners, matched, platform_secret, secret_accounts):
    """
    Sort a delivery's changes: sales, reminders, or refused. See
    services/sales/routing.py for the rules and why each change is checked on
    its own.

    Returns (the payload with only the reminder-path changes left in, and a
    list of (owner, change) for the sales path).
    """
    reminder_entries = []
    sales: list[tuple[NumberOwner, dict]] = []
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        waba = str(entry.get("id") or "") or None
        kept = []
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            if change.get("field") in TEMPLATE_FIELDS:
                if authorize_account_change(waba_id=waba, secret_accounts=secret_accounts,
                                            matched=matched, platform_secret=platform_secret):
                    kept.append(change)
                else:
                    logger.warning("whatsapp_change_refused", reason="account_not_ours")
                continue
            pid = phone_number_id_of(change)
            verdict = authorize_change(
                phone_number_id=pid, waba_id=waba, owners=owners.get(pid or "", []),
                matched=matched, platform_secret=platform_secret,
            )
            if verdict.route == "sales":
                if change.get("field", "messages") == "messages":
                    sales.append((verdict.owner, change))
            elif verdict.route == "reminder":
                kept.append(change)
            else:
                logger.warning("whatsapp_change_refused", reason=verdict.reason,
                               agent_id=str(verdict.owner.agent_id) if verdict.owner else None)
        if kept:
            reminder_entries.append({**entry, "changes": kept})
    return {**payload, "entry": reminder_entries}, sales


@router.post("/whatsapp", include_in_schema=False)
async def receive(
    request: Request,
    db: AsyncSession = Depends(get_db),
    engine: ReminderEngine = Depends(_get_engine),
):
    """Taps, replies and STOP for reminders; enquiries for sales agents."""
    raw = await request.body()
    owners, agent_secrets, secret_accounts = await _number_owners(db)
    platform_secret = get_settings().WHATSAPP_APP_SECRET

    if not (platform_secret or agent_secrets):
        logger.warning("whatsapp_webhook_not_configured")
        return Response(status_code=503)

    header = request.headers.get("X-Hub-Signature-256")
    matched = matched_secrets(
        [platform_secret, *agent_secrets], lambda secret: signature_ok(raw, header, secret)
    )
    if not matched:
        logger.warning("whatsapp_signature_rejected")
        return Response(status_code=403)

    try:
        payload = json.loads(raw)
    except ValueError:
        logger.warning("whatsapp_body_not_json")
        return Response(status_code=200)
    if not isinstance(payload, dict):
        return Response(status_code=200)

    payload, sales_changes = _split_changes(
        payload, owners, matched, platform_secret, secret_accounts
    )

    # ---- Sales: write it down, then answer. See services/sales/inbound.py.
    #
    # The one place this endpoint does not answer 200 after a good signature:
    # if a customer's message cannot be saved, Meta must send it again, or it
    # is lost. Reminders in the same delivery are not handled yet at that
    # point, so the retry does not double them.
    if sales_changes:
        conversation_ids: set = set()
        try:
            for owner, change in sales_changes:
                result = await ingest_change(
                    db, agent_id=owner.agent_id, phone_number_id=owner.phone_number_id,
                    value=change.get("value") or {},
                )
                conversation_ids |= result.conversation_ids
            await db.commit()
        except Exception as exc:  # noqa: BLE001
            await db.rollback()
            logger.error("sales_ingest_failed", error=str(exc))
            return Response(status_code=503)
        try:
            redis = get_redis_sync()
        except RuntimeError:
            redis = None
        for conversation_id in conversation_ids:
            await sales_queue.push(redis, conversation_id)

    try:
        for message, contact_wa_id in _messages(payload):
            await _handle_one(message, contact_wa_id, db=db, engine=engine)
    except Exception as exc:  # noqa: BLE001 — see module docstring
        logger.error("whatsapp_webhook_error", error=str(exc))

    # Template approvals pushed by Meta: approved, rejected, paused, or moved
    # to another category. Same signature, same always-200 rule. The
    # scheduled sync stays as the safety net for anything missed here.
    try:
        for waba, field_name, value in _template_changes(payload):
            outcome = await apply_webhook_change(db, waba, field_name, value)
            logger.info("whatsapp_template_webhook", business_account_id=waba,
                        field=field_name, outcome=outcome)
    except Exception as exc:  # noqa: BLE001 — see module docstring
        await db.rollback()
        logger.error("whatsapp_template_webhook_error", error=str(exc))

    return Response(status_code=200)


def _template_changes(payload: dict):
    """
    Yield (business account id, field, value) for template changes.

    These arrive on the WhatsApp Business Account object: entry.id is the
    account, change.field names the kind. Only fields the app subscribed to
    in Meta's App Dashboard are ever sent.
    """
    if payload.get("object") != "whatsapp_business_account":
        return
    for entry in payload.get("entry") or []:
        waba = str(entry.get("id") or "")
        for change in entry.get("changes") or []:
            if change.get("field") in TEMPLATE_FIELDS and waba:
                yield waba, change["field"], change.get("value") or {}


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
        await _handle_button(message, wa_id, db=db, engine=engine)
        return

    if kind == "text":
        text = (message.get("text") or {}).get("body")
        if is_stop_word(text):
            opted_out = await _handle_stop(wa_id, db=db)
            if opted_out:
                # One last message, confirming the stop. It is the reply to
                # their own STOP, so it is the only thing they would expect.
                agent = await _latest_agent_for([p.id for p in opted_out], db=db)
                await send_reply(agent, wa_id, "stop", name=opted_out[0].name)
        else:
            # Someone typed a real sentence at a reminder. Nothing here can
            # answer it in words: an LLM chatting back is how a service number
            # starts looking like a bot to Meta. The owner's fixed reply
            # ("please tap a button") is sent instead, if he wrote one.
            # The last digits are enough to follow a problem; a log is not the
            # place for people's phone numbers.
            logger.info("whatsapp_text_received", wa_id=f"...{str(wa_id or '')[-4:]}")
            people = await _people_for_number(wa_id, db=db)
            people = [p for p in people if p.opted_out_at is None]
            if people:
                agent = await _latest_agent_for([p.id for p in people], db=db)
                await send_reply(agent, wa_id, "other", name=people[0].name)
        return

    logger.info("whatsapp_message_ignored", kind=kind)


async def _handle_button(
    message: dict, wa_id: str | None, *, db: AsyncSession, engine: ReminderEngine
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
        # Only when the tap actually closed it. A second tap, or a tap on a
        # reminder already missed, must not be told "marked as done".
        if changed:
            await _reply_for_occurrence(occurrence_uuid, wa_id, "done", db=db)
    elif action == "snooze":
        until = await engine.snooze(occurrence_uuid, channel="whatsapp")
        logger.info(
            "whatsapp_answer_snooze",
            occurrence_id=occurrence_id,
            until=until.isoformat() if until else None,
        )
        if until is not None:
            await _reply_for_occurrence(
                occurrence_uuid, wa_id, "snooze", db=db, until=until
            )
    elif action == "stop":
        # "Cancel reminder" on the renewal template. It stops this person's
        # reminders exactly as a typed STOP does — a button that said "cancel"
        # and only cancelled one night would be a lie.
        if await _opt_out_by_occurrence(occurrence_uuid, db=db):
            await _reply_for_occurrence(occurrence_uuid, wa_id, "stop", db=db)
    else:
        # "paid" and "said_paid" belong to Vasool's invoice template, which
        # has no invoices to act on yet. Logged rather than dropped silently,
        # so phase 5 can see them arriving.
        logger.info(
            "whatsapp_action_not_implemented",
            action=action,
            occurrence_id=occurrence_id,
        )


async def _handle_stop(wa_id: str | None, *, db: AsyncSession) -> list[Person]:
    """
    Somebody said stop. Every reminder for them ends, on every channel.

    Matching is on the last ten digits rather than the exact string, because
    the number Meta reports and the number typed into the dashboard rarely
    agree on the country code, the spaces or the leading zero. Ten digits is
    enough to identify an Indian mobile and short enough to survive all three
    spellings.

    Returns the people it opted out, so the caller can confirm the stop.
    """
    people = [
        p for p in await _people_for_number(wa_id, db=db) if p.opted_out_at is None
    ]

    if not people:
        logger.warning("whatsapp_stop_no_match")
        return []

    now = datetime.now(timezone.utc)
    for person in people:
        person.opted_out_at = now
        person.opt_out_reason = "Said STOP on WhatsApp"
        person.updated_at = now
        logger.info("person_opted_out", person_id=str(person.id), via="whatsapp")

    await _cancel_pending_for([p.id for p in people], db=db, now=now)
    await db.commit()
    return people


async def _opt_out_by_occurrence(occurrence_id: UUID, *, db: AsyncSession) -> bool:
    """Opt out whoever this occurrence belongs to. True if they were opted out now."""
    result = await db.execute(
        select(Person)
        .join(Reminder, Reminder.person_id == Person.id)
        .join(Occurrence, Occurrence.reminder_id == Reminder.id)
        .where(Occurrence.id == occurrence_id)
    )
    person = result.scalars().first()
    if person is None or person.opted_out_at is not None:
        return False

    now = datetime.now(timezone.utc)
    person.opted_out_at = now
    person.opt_out_reason = "Tapped Cancel reminder on WhatsApp"
    person.updated_at = now
    await _cancel_pending_for([person.id], db=db, now=now)
    await db.commit()
    logger.info("person_opted_out", person_id=str(person.id), via="whatsapp-button")
    return True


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


# ---------------------------------------------------------------- replies


async def _people_for_number(wa_id: str | None, *, db: AsyncSession) -> list[Person]:
    """Everyone on file with this number, matched on its last ten digits."""
    if not wa_id:
        return []
    tail = "".join(ch for ch in wa_id if ch.isdigit())[-10:]
    if len(tail) < 10:
        logger.warning("whatsapp_number_unmatched")
        return []
    result = await db.execute(select(Person))
    return [
        p
        for p in result.scalars().all()
        if _tail(p.whatsapp) == tail or _tail(p.phone) == tail
    ]


async def _latest_agent_for(person_ids: list, *, db: AsyncSession):
    """
    The agent that last reminded one of these people.

    A typed message carries no reminder, only a number, and the same number can
    sit under two agents — Amma's son's reminders and her clinic's. The one
    that wrote to her most recently is the one she is answering.
    """
    if not person_ids:
        return None
    result = await db.execute(
        select(Reminder)
        .options(joinedload(Reminder.agent))
        .join(Occurrence, Occurrence.reminder_id == Reminder.id)
        .where(Reminder.person_id.in_(person_ids), Occurrence.due_at <= datetime.now(timezone.utc))
        .order_by(Occurrence.due_at.desc())
        .limit(1)
    )
    reminder = result.scalars().first()
    if reminder is None:
        result = await db.execute(
            select(Reminder)
            .options(joinedload(Reminder.agent))
            .where(Reminder.person_id.in_(person_ids))
            .limit(1)
        )
        reminder = result.scalars().first()
    return reminder.agent if reminder else None


async def _reply_for_occurrence(
    occurrence_id: UUID,
    wa_id: str | None,
    action: str,
    *,
    db: AsyncSession,
    until: datetime | None = None,
) -> None:
    """Send the owner's reply for a tap on this occurrence. Never raises."""
    try:
        result = await db.execute(
            select(Reminder)
            .options(joinedload(Reminder.agent), joinedload(Reminder.person))
            .join(Occurrence, Occurrence.reminder_id == Reminder.id)
            .where(Occurrence.id == occurrence_id)
        )
        reminder = result.scalars().first()
        if reminder is None:
            return
        person = reminder.person
        await send_reply(
            reminder.agent,
            wa_id,
            action,
            name=person.name if person else "",
            reminder=reminder.title,
            time=friendly_time(until, person.timezone if person else None),
        )
    except Exception as exc:  # noqa: BLE001 — the tap is handled; the reply is extra
        logger.error("whatsapp_reply_lookup_failed", action=action, error=str(exc))
