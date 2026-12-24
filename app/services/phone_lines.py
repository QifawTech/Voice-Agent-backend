"""
Voice Agent Platform — Connecting an Agent's Own Phone Line

The problem: a clinic buys its own phone line so Amma's 9pm reminder call shows
the clinic's number, and then has no way to use it.

Before this module, the only way to connect a line was for one of us to log in
to the server, put the carrier's details in .env, run
scripts/provision_sip_trunk.py, and paste the id it printed into the clinic's
settings. A clinic owner can do none of that. So the line simply never got
connected, and every call went out on the platform's line.

Now the owner types what the carrier gave them — an address, a username, a
password and the number — into Agent config and presses Save. The server
registers the line with the call server (LiveKit) and keeps the id itself.

What "registering" means, physically
------------------------------------
The call server is the switchboard. It cannot ring anyone until it has been
told which carrier to send the call through and how to log in to it. That
instruction is a "trunk", and registering one gives back an id. Every reminder
call on the agent then names that id.

Registering does not ring the carrier. The call server only stores the
details, so a wrong password is only found when the first real call is placed.
The dashboard says so plainly instead of showing a green tick that means less
than it looks.

When the line changes
---------------------
Any change to the address, username, password, transport or number registers a
NEW line first, saves its id, and only then removes the old one. If anything
fails part-way, the agent still has a working line: either the old one or the
new one, never neither. If saving to the database fails after the new line was
registered, the new line is removed again so nothing is left behind.

Which lines this module will ever remove
----------------------------------------
Only ones it registered itself — marked by the fingerprint it writes next to
the id. Never the platform's own line, and never an id somebody typed by hand
before this existed. Removing the platform's line by mistake would stop every
reminder call for every customer at once.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from livekit import api

from app.config import get_settings
from app.logger import get_logger
from app.models.channel_setting import ChannelSetting
from app.services.channel_settings import _UNREADABLE, _read_secrets
from app.services.channels.voice import _http_url

logger = get_logger(__name__)

_TRANSPORTS = {
    "udp": api.SIP_TRANSPORT_UDP,
    "tcp": api.SIP_TRANSPORT_TCP,
    "tls": api.SIP_TRANSPORT_TLS,
}

# Replaced by the tests, so they can register a hundred lines without a
# LiveKit server — the same reason VoiceChannel takes an api_factory.
_api_factory: Callable[[], Any] | None = None


def use_api(factory: Callable[[], Any] | None) -> None:
    """Point this module at a different call-server client. Tests only."""
    global _api_factory
    _api_factory = factory


def _client():
    if _api_factory is not None:
        return _api_factory()
    settings = get_settings()
    return api.LiveKitAPI(
        url=_http_url(settings.LIVEKIT_URL),
        api_key=settings.LIVEKIT_API_KEY,
        api_secret=settings.LIVEKIT_API_SECRET,
    )


class LineError(Exception):
    """The line could not be connected. The message is for the owner."""


# ----------------------------------------------------------------
# What the owner asked for
# ----------------------------------------------------------------


@dataclass(frozen=True)
class LineDetails:
    """Everything the call server needs to send a call through a carrier."""

    address: str
    username: str | None
    password: str | None
    transport: str
    number: str

    def fingerprint(self) -> str:
        """
        A stamp of these exact details, so a save that changed nothing does
        not register a second line.

        Keyed with the server's SECRET_KEY rather than a plain hash: the stamp
        sits in plain JSON, and a plain hash of a short password can be
        reversed by guessing.
        """
        blob = json.dumps(
            [self.address, self.username, self.password, self.transport, self.number]
        ).encode("utf-8")
        key = get_settings().SECRET_KEY.encode("utf-8")
        return hmac.new(key, blob, hashlib.sha256).hexdigest()


def wanted(row: ChannelSetting | None) -> LineDetails | None:
    """
    The line this row asks for, or None when it asks for no line of its own.

    None covers: no row, a row switched off, and a row on the platform's line.
    """
    if row is None or row.channel != "call" or not row.is_enabled:
        return None
    config = dict(row.config or {})
    if config.get("line") != "own":
        return None
    try:
        secrets = _read_secrets(row)
    except ValueError:
        raise LineError(_UNREADABLE) from None
    if not (config.get("sip_address") and config.get("from_number")):
        # apply_update refuses this; kept so a row edited by hand cannot reach
        # the call server half-filled.
        raise LineError("Fill in the carrier SIP address and the caller number.")
    return LineDetails(
        address=config["sip_address"],
        username=config.get("sip_username") or None,
        password=secrets.get("sip_password") or None,
        transport=config.get("sip_transport") or "udp",
        number=config["from_number"],
    )


def managed_trunk(row: ChannelSetting | None) -> str | None:
    """
    The line id on this row, but only if this module registered it.

    The fingerprint is the mark. An id with no fingerprint was typed by hand
    and belongs to whoever typed it; the platform's own line belongs to every
    customer. Neither is ever removed from here.
    """
    if row is None:
        return None
    config = row.config or {}
    trunk = config.get("outbound_trunk_id")
    if not trunk or not config.get("line_fingerprint"):
        return None
    if trunk == get_settings().SIP_OUTBOUND_TRUNK_ID:
        return None
    return trunk


@dataclass(frozen=True)
class LinePlan:
    create: LineDetails | None  # register this line
    retire: str | None  # then remove this old one, after the save is committed


def plan(row: ChannelSetting) -> LinePlan:
    """Compare what the owner asked for with what is registered."""
    desired = wanted(row)
    current = managed_trunk(row)
    if desired is None:
        return LinePlan(create=None, retire=current)
    if current and (row.config or {}).get("line_fingerprint") == desired.fingerprint():
        return LinePlan(create=None, retire=None)
    return LinePlan(create=desired, retire=current)


def record(
    row: ChannelSetting,
    trunk_id: str | None,
    details: LineDetails | None,
    *,
    now: datetime,
) -> None:
    """Write the registered line onto the row, or clear it."""
    config = dict(row.config or {})
    if trunk_id and details:
        config["outbound_trunk_id"] = trunk_id
        config["line_fingerprint"] = details.fingerprint()
        config["line_connected_at"] = now.isoformat()
    else:
        for key in ("outbound_trunk_id", "line_fingerprint", "line_connected_at"):
            config.pop(key, None)
    # A new dict, not an in-place edit: the JSON column only notices assignment.
    row.config = config


# ----------------------------------------------------------------
# Talking to the call server
# ----------------------------------------------------------------


_UNREACHABLE = (
    "The call server could not be reached, so nothing was changed. Try again "
    "in a minute. If it keeps failing, the phone service on the server is "
    "probably not running — tell support."
)


def _explain(exc: Exception) -> str:
    """Turn a call-server failure into a sentence for the owner."""
    if isinstance(exc, (OSError, asyncio.TimeoutError)) or "connect" in type(exc).__name__.lower():
        return _UNREACHABLE
    detail = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    return f"The call server would not accept this phone line: {detail}"


async def register(agent_id: Any, details: LineDetails) -> str:
    """Register a line with the call server and return its id. Raises LineError."""
    transport = _TRANSPORTS.get(details.transport)
    if transport is None:
        raise LineError(f"Transport must be one of: {', '.join(_TRANSPORTS)}.")

    request = api.CreateSIPOutboundTrunkRequest(
        trunk=api.SIPOutboundTrunkInfo(
            name=f"agent {agent_id}",
            # So a line can always be traced back to the agent that owns it,
            # even from the call server's own list.
            metadata=json.dumps({"agent_id": str(agent_id), "managed_by": "agent-config"}),
            address=details.address,
            transport=transport,
            numbers=[details.number],
            auth_username=details.username or "",
            auth_password=details.password or "",
        )
    )

    lkapi = _client()
    try:
        trunk = await lkapi.sip.create_sip_outbound_trunk(request)
    except Exception as exc:  # noqa: BLE001 — every failure becomes a sentence
        # The address and number, never the password.
        logger.error(
            "phone_line_register_failed",
            agent_id=str(agent_id),
            address=details.address,
            number=details.number,
            error=f"{type(exc).__name__}: {exc}",
        )
        raise LineError(_explain(exc)) from None
    finally:
        await lkapi.aclose()

    logger.info(
        "phone_line_registered",
        agent_id=str(agent_id),
        trunk_id=trunk.sip_trunk_id,
        address=details.address,
        number=details.number,
    )
    return trunk.sip_trunk_id


async def unregister(trunk_id: str) -> bool:
    """
    Remove a line from the call server. Never raises.

    Called after the database already points somewhere else, so a failure here
    leaves an unused entry on the call server, not a broken reminder. It is
    logged loudly so it can be tidied by hand.
    """
    if not trunk_id or trunk_id == get_settings().SIP_OUTBOUND_TRUNK_ID:
        return False
    lkapi = _client()
    try:
        await lkapi.sip.delete_sip_trunk(api.DeleteSIPTrunkRequest(sip_trunk_id=trunk_id))
    except Exception as exc:  # noqa: BLE001
        if "not found" in str(exc).lower() or "not_found" in str(exc).lower():
            return True  # already gone, which is what was wanted
        logger.warning(
            "phone_line_unregister_failed",
            trunk_id=trunk_id,
            error=f"{type(exc).__name__}: {exc}",
        )
        return False
    finally:
        await lkapi.aclose()
    logger.info("phone_line_unregistered", trunk_id=trunk_id)
    return True


async def check(trunk_id: str, number: str | None) -> tuple[bool, str]:
    """Ask the call server whether it still knows this line. Rings nobody."""
    lkapi = _client()
    try:
        response = await lkapi.sip.list_sip_outbound_trunk(
            api.ListSIPOutboundTrunkRequest(trunk_ids=[trunk_id])
        )
    except Exception as exc:  # noqa: BLE001
        return False, (
            _UNREACHABLE
            if _explain(exc) == _UNREACHABLE
            else f"Could not ask the call server about your line: {exc}"
        )
    finally:
        await lkapi.aclose()

    if not any(t.sip_trunk_id == trunk_id for t in response.items):
        return False, (
            "The call server has no record of your phone line. Press Save on "
            "Phone calls to connect it again."
        )
    return True, (
        f"Your phone line is connected to the call server, calling from "
        f"{number or 'your number'}. Your carrier checks the SIP password only "
        "when a real call is placed, so use “Send now” on a reminder to ring a "
        "phone and be sure."
    )


# ----------------------------------------------------------------
# The save, in three steps
# ----------------------------------------------------------------


@dataclass(frozen=True)
class LineChange:
    created: str | None  # registered during this save
    retire: str | None  # to remove once the save is committed


async def prepare(row: ChannelSetting, agent_id: Any, *, now: datetime) -> LineChange:
    """
    Before the commit: register the new line if one is needed, and write its
    id onto the row. Raises LineError, in which case nothing was registered.
    """
    todo = plan(row)
    if todo.create is not None:
        trunk_id = await register(agent_id, todo.create)
        record(row, trunk_id, todo.create, now=now)
        return LineChange(created=trunk_id, retire=todo.retire)
    if todo.retire is not None:
        record(row, None, None, now=now)
    return LineChange(created=None, retire=todo.retire)


async def finish(change: LineChange) -> None:
    """After the commit: remove the line the row no longer points at."""
    if change.retire:
        await unregister(change.retire)


async def undo(change: LineChange) -> None:
    """The commit failed: remove the line registered for it."""
    if change.created:
        await unregister(change.created)
