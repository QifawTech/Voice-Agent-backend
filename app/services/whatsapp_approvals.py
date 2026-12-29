"""
Voice Agent Platform — Which WhatsApp templates Meta has approved

The problem: a template that is not approved fails at Meta, after we send.

Each failure counts against the sending number's quality score. And a
template can change under us: Meta can pause it, reject an edit, or refile it
from utility to marketing (it did exactly that to `medicine_due` on the test
account). So the resolver must check Meta's real status before choosing a
template, not trust our list.

What this does
--------------
`sync()` reads the account's templates from Meta (a GET; it never creates,
edits or deletes anything) and stores one row per template and language.
`load_book()` reads those rows back as an ApprovalBook, which is what the
resolver and the preview consult.

An account that has never been synced gets the two templates known to be
approved before syncing existed (KNOWN_BEFORE_SYNC), and the book says so.
That keeps today's WhatsApp reminders working the day this ships.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.logger import get_logger
from app.models.whatsapp_template_status import (
    SYNC_MARKER,
    WhatsAppTemplateStatus,
    WhatsAppTemplateSync,
)
from app.services.whatsapp_templates import KNOWN_BEFORE_SYNC, LiveTemplate

logger = get_logger(__name__)


@dataclass
class ApprovalBook:
    """What Meta holds for one WhatsApp account, as far as we know."""

    # "synced": read from Meta at synced_at. "assumed": never synced, so only
    # the templates known before syncing are counted.
    source: str
    business_account_id: str = ""
    synced_at: datetime | None = None
    templates: dict[tuple[str, str], LiveTemplate] = field(default_factory=dict)

    def live(self, name: str, language: str) -> LiveTemplate | None:
        return self.templates.get((name, language))

    def describe(self) -> str:
        if self.source == "synced" and self.synced_at:
            return f"Checked with Meta on {self.synced_at:%d %b %Y %H:%M} UTC."
        return (
            "Not yet checked with Meta for this account, so only the two "
            "templates approved before checking existed are used."
        )

    def is_stale(self, now: datetime | None = None, hours: int | None = None) -> bool:
        """
        Whether the last successful sync is older than the stale limit.

        Stale approvals are still used: a template Meta approved yesterday is
        almost always still approved today, and refusing to send would stop
        every reminder because a sync job hiccuped. The preview and the
        dashboard say so, and a template Meta refuses at send time is marked
        unavailable at once (mark_unavailable), so the next send skips it.
        """
        if self.source != "synced" or self.synced_at is None:
            return False
        if hours is None:
            from app.config import get_settings

            hours = get_settings().WHATSAPP_TEMPLATE_STALE_HOURS
        if hours <= 0:
            return False
        return (now or datetime.now(timezone.utc)) - self.synced_at > timedelta(hours=hours)

    @classmethod
    def assumed(cls, business_account_id: str = "") -> "ApprovalBook":
        return cls(
            source="assumed",
            business_account_id=business_account_id,
            templates={(t.name, t.language): t for t in KNOWN_BEFORE_SYNC},
        )


async def load_book(db: AsyncSession, business_account_id: str | None) -> ApprovalBook:
    """The approvals for one account; the pre-sync book if never synced."""
    if not business_account_id:
        return ApprovalBook.assumed()
    rows = (
        await db.execute(
            select(WhatsAppTemplateStatus).where(
                WhatsAppTemplateStatus.business_account_id == business_account_id
            )
        )
    ).scalars().all()
    marker = next((r for r in rows if r.name == SYNC_MARKER), None)
    if marker is None:
        return ApprovalBook.assumed(business_account_id)
    return ApprovalBook(
        source="synced",
        business_account_id=business_account_id,
        synced_at=marker.synced_at,
        templates={
            (r.name, r.language): LiveTemplate(
                name=r.name,
                language=r.language,
                status=r.status,
                category=r.category or "",
                body=r.body or "",
                buttons=tuple(r.buttons or ()),
            )
            for r in rows
            if r.name != SYNC_MARKER
        },
    )


# Meta's answers that mean the template itself cannot be used right now, as
# opposed to one message going wrong: does not exist in this language,
# paused, disabled. Seen at send time, they are written straight into the
# approvals, so the next reminder skips the template instead of failing the
# same way. The next sync puts back whatever Meta then says.
TEMPLATE_UNAVAILABLE_CODES = {132001, 132015, 132016}
UNAVAILABLE = "UNAVAILABLE"


async def mark_unavailable(
    db: AsyncSession, business_account_id: str, name: str, language: str, why: str
) -> bool:
    """Stop using one template until the next sync. True if a row changed."""
    row = (
        await db.execute(
            select(WhatsAppTemplateStatus).where(
                WhatsAppTemplateStatus.business_account_id == business_account_id,
                WhatsAppTemplateStatus.name == name,
                WhatsAppTemplateStatus.language == language,
            )
        )
    ).scalar_one_or_none()
    if row is None or row.status != "APPROVED":
        return False
    row.status = UNAVAILABLE
    row.rejected_reason = why[:100]
    await db.commit()
    logger.warning(
        "whatsapp_template_marked_unavailable",
        business_account_id=business_account_id,
        template=name,
        language=language,
        why=why,
    )
    return True


def _read_template(item: dict) -> dict:
    """One template from Meta's list, reduced to what we keep."""
    body = ""
    buttons: list[str] = []
    for component in item.get("components") or []:
        kind = (component.get("type") or "").upper()
        if kind == "BODY":
            body = component.get("text") or ""
        elif kind == "BUTTONS":
            buttons = [
                b.get("text") or ""
                for b in component.get("buttons") or []
                if (b.get("type") or "").upper() == "QUICK_REPLY"
            ]
    reason = item.get("rejected_reason")
    return {
        "name": item.get("name") or "",
        "language": item.get("language") or "",
        "status": (item.get("status") or "UNKNOWN").upper(),
        "category": (item.get("category") or "").upper() or None,
        "body": body,
        "buttons": buttons,
        "meta_template_id": str(item.get("id") or "") or None,
        "rejected_reason": None if reason in (None, "NONE") else str(reason)[:100],
        # Kept whole for the Sales Assistant's templates (headers, footers,
        # every button type). The reminder engine reads only body and buttons.
        "components": item.get("components") or [],
        "parameter_format": (str(item.get("parameter_format") or "positional")).lower()[:12],
    }


@dataclass
class SyncReport:
    business_account_id: str
    templates: int
    approved: int
    synced_at: datetime


class SyncError(Exception):
    """Meta could not be read. The message says why, in plain words."""


async def sync(
    db: AsyncSession,
    *,
    business_account_id: str,
    access_token: str,
    api_version: str,
    timeout: int = 20,
    client: httpx.AsyncClient | None = None,
) -> SyncReport:
    """
    Copy this account's template statuses from Meta. Read-only at Meta.

    Replaces the account's rows in one transaction, so a reader sees either
    the old list or the new one, never half of each.
    """
    if not business_account_id:
        raise SyncError("No WhatsApp Business Account ID is set for this agent.")
    if not access_token:
        raise SyncError("No WhatsApp access token is set for this agent.")

    from app.config import get_settings  # in the function, like the others in this file

    url = f"{get_settings().WHATSAPP_GRAPH_BASE_URL}/{api_version}/{business_account_id}/message_templates"
    params = {
        "fields": "id,name,language,status,category,components,rejected_reason,parameter_format",
        "limit": "100",
    }
    headers = {"Authorization": f"Bearer {access_token}"}
    items: list[dict] = []
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=timeout)
    try:
        next_url: str | None = url
        pages = 0
        while next_url and pages < 50:
            response = await client.get(
                next_url, params=params if next_url == url else None, headers=headers
            )
            if response.status_code >= 400:
                try:
                    message = response.json().get("error", {}).get("message")
                except ValueError:
                    message = None
                raise SyncError(
                    f"Meta refused the template list (HTTP {response.status_code})"
                    + (f": {message}" if message else ".")
                )
            data = response.json()
            items.extend(data.get("data") or [])
            next_url = (data.get("paging") or {}).get("next")
            pages += 1
    except httpx.HTTPError as exc:
        raise SyncError(f"Could not reach Meta: {exc}") from exc
    finally:
        if own_client:
            await client.aclose()

    now = datetime.now(timezone.utc)
    await db.execute(
        delete(WhatsAppTemplateStatus).where(
            WhatsAppTemplateStatus.business_account_id == business_account_id
        )
    )
    seen: set[tuple[str, str]] = set()
    approved = 0
    for item in items:
        row = _read_template(item)
        key = (row["name"], row["language"])
        if not row["name"] or key in seen:
            continue
        seen.add(key)
        approved += row["status"] == "APPROVED"
        db.add(WhatsAppTemplateStatus(business_account_id=business_account_id, synced_at=now, **row))
    db.add(
        WhatsAppTemplateStatus(
            business_account_id=business_account_id,
            name=SYNC_MARKER,
            language="*",
            status="SYNCED",
            synced_at=now,
        )
    )
    await db.commit()
    logger.info(
        "whatsapp_templates_synced",
        business_account_id=business_account_id,
        templates=len(seen),
        approved=approved,
    )
    return SyncReport(business_account_id, len(seen), approved, now)


# ------------------------------------------------------------ every attempt


async def record_attempt(
    db: AsyncSession,
    business_account_id: str,
    trigger: str,
    *,
    error: str | None = None,
    at: datetime | None = None,
) -> None:
    """Write how this attempt went. The status rows are not touched."""
    if not business_account_id:
        return
    now = at or datetime.now(timezone.utc)
    row = await db.get(WhatsAppTemplateSync, business_account_id)
    if row is None:
        row = WhatsAppTemplateSync(business_account_id=business_account_id, failures_in_a_row=0)
        db.add(row)
    row.last_attempt_at = now
    row.last_trigger = trigger
    if error is None:
        row.last_success_at = now
        row.last_error = None
        row.failures_in_a_row = 0
    else:
        row.last_error = error[:2000]
        row.failures_in_a_row = (row.failures_in_a_row or 0) + 1
    await db.commit()


async def sync_and_record(
    db: AsyncSession,
    *,
    business_account_id: str,
    access_token: str,
    api_version: str,
    timeout: int = 20,
    client: httpx.AsyncClient | None = None,
    trigger: str = "manual",
) -> SyncReport:
    """
    sync(), and a record of the attempt either way.

    On failure the account's status rows are exactly what they were: sync()
    only deletes them inside the transaction that writes the new ones, and a
    failure rolls that whole transaction back.
    """
    try:
        report = await sync(
            db,
            business_account_id=business_account_id,
            access_token=access_token,
            api_version=api_version,
            timeout=timeout,
            client=client,
        )
    except SyncError as exc:
        await db.rollback()
        await record_attempt(db, business_account_id, trigger, error=str(exc))
        logger.warning("whatsapp_sync_failed", business_account_id=business_account_id,
                       trigger=trigger, error=str(exc))
        raise
    except Exception as exc:  # noqa: BLE001 — saving failed; the old rows survive the rollback
        await db.rollback()
        message = f"Read Meta, but could not save the result: {type(exc).__name__}"
        try:
            await record_attempt(db, business_account_id, trigger, error=message)
        except Exception:  # noqa: BLE001
            await db.rollback()
        logger.error("whatsapp_sync_save_failed", business_account_id=business_account_id, error=str(exc))
        raise SyncError(message) from exc
    await record_attempt(db, business_account_id, trigger, at=report.synced_at)
    return report


async def sync_state(db: AsyncSession, business_account_id: str | None) -> dict:
    """What the dashboard shows about syncing, for one account."""
    from app.config import get_settings

    settings = get_settings()
    row = await db.get(WhatsAppTemplateSync, business_account_id) if business_account_id else None
    return {
        "last_attempt_at": row.last_attempt_at if row else None,
        "last_success_at": row.last_success_at if row else None,
        "last_error": row.last_error if row else None,
        "last_trigger": row.last_trigger if row else None,
        "failures_in_a_row": row.failures_in_a_row if row else 0,
        "sync_every_minutes": settings.WHATSAPP_TEMPLATE_SYNC_MINUTES,
        "stale_after_hours": settings.WHATSAPP_TEMPLATE_STALE_HOURS,
    }


# ------------------------------------------------------------ the schedule


@dataclass(frozen=True)
class SyncTarget:
    business_account_id: str
    access_token: str
    api_version: str
    timeout: int


async def accounts_to_sync(db: AsyncSession) -> list[SyncTarget]:
    """
    Every WhatsApp account some agent can send from, once each.

    The platform's account, plus each agent's own saved account. An agent
    whose saved token cannot be decrypted is left out and logged; it would
    fail to send anyway, and Agent config already says why.
    """
    from app.config import get_settings
    from app.models.agent import Agent
    from app.models.channel_setting import ChannelSetting
    from app.services.channel_settings import _read_secrets

    settings = get_settings()
    found: dict[str, SyncTarget] = {}
    if settings.WHATSAPP_BUSINESS_ACCOUNT_ID and settings.WHATSAPP_ACCESS_TOKEN:
        found[settings.WHATSAPP_BUSINESS_ACCOUNT_ID] = SyncTarget(
            settings.WHATSAPP_BUSINESS_ACCOUNT_ID,
            settings.WHATSAPP_ACCESS_TOKEN,
            settings.WHATSAPP_API_VERSION,
            settings.WHATSAPP_TIMEOUT_SECONDS,
        )
    rows = (
        await db.execute(
            select(ChannelSetting)
            .join(Agent, Agent.id == ChannelSetting.agent_id)
            .where(
                ChannelSetting.channel == "whatsapp",
                ChannelSetting.is_enabled.is_(True),
                Agent.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    for row in rows:
        waba = (row.config or {}).get("business_account_id") or ""
        if not waba or waba in found:
            continue
        try:
            token = _read_secrets(row).get("access_token") or ""
        except ValueError:
            logger.error("whatsapp_sync_secrets_unreadable", agent_id=str(row.agent_id))
            continue
        if token:
            found[waba] = SyncTarget(
                waba, token, settings.WHATSAPP_API_VERSION, settings.WHATSAPP_TIMEOUT_SECONDS
            )
    return list(found.values())


async def sync_all(session_factory, trigger: str = "scheduled") -> dict[str, str]:
    """Sync every account, each in its own session. Never raises."""
    results: dict[str, str] = {}
    try:
        async with session_factory() as db:
            targets = await accounts_to_sync(db)
    except Exception as exc:  # noqa: BLE001
        logger.error("whatsapp_sync_targets_failed", error=str(exc))
        return {"*": f"error: {type(exc).__name__}"}
    for target in targets:
        try:
            async with session_factory() as db:
                report = await sync_and_record(
                    db,
                    business_account_id=target.business_account_id,
                    access_token=target.access_token,
                    api_version=target.api_version,
                    timeout=target.timeout,
                    trigger=trigger,
                )
            results[target.business_account_id] = f"ok: {report.templates} templates, {report.approved} approved"
        except Exception as exc:  # noqa: BLE001 — one account must not stop the others
            results[target.business_account_id] = f"failed: {exc}"
    return results


# ------------------------------------------------------------ the webhook

# Meta's template webhook fields (WhatsApp Business Account object).
STATUS_FIELD = "message_template_status_update"
CATEGORY_FIELD = "template_category_update"
TEMPLATE_FIELDS = (STATUS_FIELD, CATEGORY_FIELD)

# Events that are not a status of their own. FLAGGED is a quality warning:
# the template still sends. REINSTATED is a paused template coming back.
_EVENT_STATUS = {"REINSTATED": "APPROVED", "FLAGGED": None, "UNFLAGGED": None}


async def apply_webhook_change(
    db: AsyncSession, business_account_id: str, field_name: str, value: dict
) -> str:
    """
    One template change pushed by Meta. Returns what happened, for the log.

    Only rows a sync already wrote are updated: the webhook never creates a
    template we have not read in full, because a row without Meta's wording
    could not be checked against what we fill in. Unknown templates wait for
    the next sync.
    """
    name = value.get("message_template_name") or ""
    language = value.get("message_template_language") or ""
    template_id = str(value.get("message_template_id") or "")
    query = select(WhatsAppTemplateStatus).where(
        WhatsAppTemplateStatus.business_account_id == business_account_id
    )
    rows = (await db.execute(query)).scalars().all()
    row = next((r for r in rows if r.name == name and r.language == language), None)
    if row is None and template_id:
        row = next((r for r in rows if r.meta_template_id == template_id), None)
    if row is None or row.name == SYNC_MARKER:
        return "unknown template; the next sync will read it"

    now = datetime.now(timezone.utc)
    if field_name == STATUS_FIELD:
        event = (value.get("event") or "").upper()
        if not event:
            return "no event"
        status = _EVENT_STATUS.get(event, event)
        if status is None:
            return f"{event} noted; status unchanged"
        row.status = status
        reason = value.get("reason")
        row.rejected_reason = None if reason in (None, "NONE") else str(reason)[:100]
        if value.get("message_template_category"):
            row.category = str(value["message_template_category"]).upper()
    elif field_name == CATEGORY_FIELD:
        new = (value.get("new_category") or value.get("correct_category") or "").upper()
        if not new:
            return "no category"
        row.category = new
    else:
        return "not a template field"
    row.synced_at = now
    await db.commit()
    logger.info(
        "whatsapp_template_webhook_applied",
        business_account_id=business_account_id,
        template=row.name,
        language=row.language,
        status=row.status,
        category=row.category,
    )
    return f"{row.name} ({row.language}): {row.status}, {row.category}"
