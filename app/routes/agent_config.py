"""
Voice Agent Platform — Agent Config Routes

The problem: reminders went out from the platform's number, not the owner's.

A clinic reminding Amma about her 9pm tablet wants the WhatsApp to come from
the clinic's number and the email from the clinic's address. These routes let
the owner save those details from the dashboard instead of asking us to edit
`.env` on the server.

    GET    /api/v1/agents/{id}/channel-settings               all three channels
    PUT    /api/v1/agents/{id}/channel-settings/{channel}     save one
    DELETE /api/v1/agents/{id}/channel-settings/{channel}     forget it, use the platform's
    POST   /api/v1/agents/{id}/channel-settings/{channel}/test   prove it works

Passwords and tokens are encrypted before they are stored and never come back
out of these routes. See services/channel_settings.py.

Saving phone details with "my own line" also registers that line with the call
server, so a clinic can connect the line it bought without anyone touching the
server. See services/phone_lines.py.

The test button matters as much as the save button. A mistyped SMTP password
looks exactly like a correct one until 21:00, when Amma's reminder fails to
send. Testing at save time moves that discovery from her evening to the
owner's afternoon.
"""

from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.logger import get_logger
from app.middleware.auth import get_current_user
from app.models.admin_user import AdminUser
from app.models.channel_setting import CONFIGURABLE_CHANNELS, ChannelSetting
from app.routes.reminders import _require_agent
from app.schemas.agent_config import (
    AgentConfigResponse,
    ChannelName,
    ChannelSettingsUpdate,
    ChannelSettingsView,
    ChannelTestRequest,
    ChannelTestResult,
)
from app.services import phone_lines
from app.services.channel_settings import (
    SettingsError,
    _EMAIL_RE,
    _agent_row,
    apply_update,
    public_view,
    resolve,
)
from app.services.channels.email import EmailChannel
from app.services.sales.numbers import number_conflict
from app.services.message_builder import Message
from app.services.timekeeping import utcnow

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Agent config"])


async def _rows(agent_id: UUID, db: AsyncSession) -> dict[str, ChannelSetting]:
    result = await db.execute(
        select(ChannelSetting).where(ChannelSetting.agent_id == agent_id)
    )
    return {row.channel: row for row in result.scalars().all()}


def _webhook_url() -> str:
    base = get_settings().PUBLIC_BASE_URL.rstrip("/")
    return f"{base}/api/v1/webhooks/whatsapp"


@router.get(
    "/agents/{agent_id}/channel-settings",
    response_model=AgentConfigResponse,
)
async def get_channel_settings(
    agent_id: UUID,
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(agent_id, current_user, db)
    rows = await _rows(agent_id, db)
    return AgentConfigResponse(
        channels=[
            ChannelSettingsView(**public_view(ch, rows.get(ch)))
            for ch in CONFIGURABLE_CHANNELS
        ],
        whatsapp_webhook_url=_webhook_url(),
    )


@router.put(
    "/agents/{agent_id}/channel-settings/{channel}",
    response_model=ChannelSettingsView,
)
async def save_channel_settings(
    payload: ChannelSettingsUpdate,
    agent_id: UUID,
    channel: ChannelName = Path(...),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(agent_id, current_user, db)
    rows = await _rows(agent_id, db)
    row = rows.get(channel)
    is_new = row is None
    if row is None:
        row = ChannelSetting(agent_id=agent_id, channel=channel, config={}, is_enabled=True)

    try:
        apply_update(row, is_enabled=payload.is_enabled, values=payload.values)
    except SettingsError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    # One number, one sales agent (services/sales/numbers.py).
    if channel == "whatsapp" and row.is_enabled:
        conflict = await number_conflict(db, agent, row.phone_number_id)
        if conflict:
            await db.rollback()
            raise HTTPException(status_code=409, detail=conflict)

    # A clinic's own phone line is registered with the call server here, before
    # the commit, so a refused line leaves the saved settings exactly as they
    # were. Raising rolls the session back.
    line = phone_lines.LineChange(created=None, retire=None)
    if channel == "call":
        try:
            line = await phone_lines.prepare(row, agent_id, now=utcnow())
        except phone_lines.LineError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    if is_new:
        db.add(row)
    try:
        await db.commit()
    except Exception:
        await phone_lines.undo(line)
        raise
    await phone_lines.finish(line)
    await db.refresh(row)

    # Which fields changed, never their values: a log line must not become the
    # place a password leaks from.
    logger.info(
        "channel_settings_saved",
        agent_id=str(agent_id),
        channel=channel,
        enabled=row.is_enabled,
        fields=sorted(payload.values),
        by=str(current_user.id),
    )
    return ChannelSettingsView(**public_view(channel, row))


@router.delete(
    "/agents/{agent_id}/channel-settings/{channel}",
    response_model=ChannelSettingsView,
)
async def delete_channel_settings(
    agent_id: UUID,
    channel: ChannelName = Path(...),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Forget this agent's own details. Reminders go back to the platform's."""
    await _require_agent(agent_id, current_user, db)
    row = (await _rows(agent_id, db)).get(channel)
    if row is not None:
        own_line = phone_lines.managed_trunk(row)
        await db.delete(row)
        await db.commit()
        if own_line:
            await phone_lines.unregister(own_line)
        logger.info(
            "channel_settings_deleted",
            agent_id=str(agent_id),
            channel=channel,
            by=str(current_user.id),
        )
    return ChannelSettingsView(**public_view(channel, None))


@router.post(
    "/agents/{agent_id}/channel-settings/{channel}/test",
    response_model=ChannelTestResult,
)
async def test_channel_settings(
    payload: ChannelTestRequest,
    agent_id: UUID,
    channel: ChannelName = Path(...),
    current_user: AdminUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Try the details a reminder on this agent would use right now.

    Tests what is saved, not what is in the form: the point is to prove the
    thing the 21:00 send will actually use.
    """
    agent = await _require_agent(agent_id, current_user, db)
    await db.refresh(agent, attribute_names=["channel_settings"])
    resolved = resolve(channel, agent)
    if not resolved.ready:
        return ChannelTestResult(ok=False, message=resolved.reason or "Not set up.")

    if channel == "email":
        to = (payload.to or "").strip()
        if not _EMAIL_RE.match(to):
            raise HTTPException(422, "Type the email address to send the test to.")
        result = await EmailChannel().send_plain(
            to_address=to,
            smtp=resolved.settings,
            message=Message(
                subject="Test from your reminder agent",
                body=(
                    f"This is a test from {agent.name}.\n\n"
                    "If you are reading this, reminder emails will reach "
                    "people from this mailbox."
                ),
            ),
        )
        if result.ok:
            return ChannelTestResult(
                ok=True, message=f"Test email sent to {to}.", source=resolved.source
            )
        return ChannelTestResult(
            ok=False,
            message=f"The mail server refused it: {result.error}",
            source=resolved.source,
        )

    if channel == "whatsapp":
        return await _test_whatsapp(resolved)

    # A test call needs somebody to answer, and costs money. Checking that the
    # line and caller number are set is as far as a button should go.
    line = resolved.settings
    own = _agent_row(agent, "call")
    if own is not None and (own.config or {}).get("line") == "own":
        ok, text = await phone_lines.check(line.trunk_id, line.from_number)
        return ChannelTestResult(ok=ok, message=text, source=resolved.source)
    return ChannelTestResult(
        ok=True,
        message=(
            f"Ready to call from {line.from_number or 'the line default number'}. "
            "Use “Send now” on a reminder to place a real test call."
        ),
        source=resolved.source,
    )


async def _test_whatsapp(resolved) -> ChannelTestResult:
    """
    Ask Meta who this number is. Sends nothing to anyone.

    A wrong token or a wrong phone number id both fail here, in the afternoon,
    instead of at 21:00.
    """
    wa = resolved.settings
    url = f"{get_settings().WHATSAPP_GRAPH_BASE_URL}/{wa.api_version}/{wa.phone_number_id}"
    try:
        async with httpx.AsyncClient(timeout=wa.timeout) as client:
            response = await client.get(
                url,
                params={"fields": "display_phone_number,verified_name"},
                headers={"Authorization": f"Bearer {wa.access_token}"},
            )
    except Exception as exc:  # noqa: BLE001
        return ChannelTestResult(
            ok=False, message=f"Could not reach WhatsApp: {exc}", source=resolved.source
        )

    try:
        body = response.json()
    except ValueError:
        body = {}

    if response.status_code >= 400:
        detail = (body.get("error") or {}).get("message") or f"HTTP {response.status_code}"
        return ChannelTestResult(
            ok=False,
            message=f"WhatsApp did not accept these details: {detail}",
            source=resolved.source,
        )

    number = body.get("display_phone_number") or "this number"
    name = body.get("verified_name")
    return ChannelTestResult(
        ok=True,
        message=f"Connected to {number}" + (f" ({name})." if name else "."),
        source=resolved.source,
    )
