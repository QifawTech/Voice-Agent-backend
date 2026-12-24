"""
Voice Agent Platform — Channel Settings

The problem: a reminder that arrives from a stranger gets ignored.

Amma's clinic sets up her 9pm tablet reminder. If the WhatsApp comes from a
number she has never seen, or the call shows a number nobody saved, she lets
it ring. The clinic wants the reminder to come from the clinic. So each agent
can now bring its own WhatsApp number, email mailbox and caller number, and
this module is the one place that decides which details a send uses.

The rule, per channel, per reminder:

    the agent saved its own details and switched them on   →  use those
    otherwise, the platform has details in .env            →  use those
    otherwise                                               →  not configured

The same rule serves Nudge reminders and Vasool payment chases, because both
are reminders on an agent and both go through the same engine.

Secrets
-------
Passwords and tokens are encrypted before they reach the database and are
never sent back to the browser. The API only reports *whether* one is saved,
so the dashboard can show "saved — leave blank to keep it". If a saved secret
cannot be decrypted (the server's ENCRYPTION_KEY changed), the channel is
reported as broken with a sentence saying so. It does **not** quietly fall
back to the platform: a clinic that chose its own number must never find its
reminders going out from somebody else's without being told.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.config import get_settings
from app.logger import get_logger
from app.models.channel_setting import CONFIGURABLE_CHANNELS, ChannelSetting
from app.services.security import decrypt_token, encrypt_token

logger = get_logger(__name__)


# ----------------------------------------------------------------
# What each channel asks for
# ----------------------------------------------------------------


@dataclass(frozen=True)
class FieldSpec:
    """One value an owner can type in for a channel."""

    name: str
    # What the owner sees on the form. Error messages use this, never `name`:
    # "fill in: Access token" is a sentence; "access_token" is a variable.
    label: str
    # "text" | "int" | "bool" | "email" | "phone" | "choice" | "sip_host"
    kind: str = "text"
    secret: bool = False
    required: bool = False
    default: Any = None
    # For kind="choice": the only values accepted.
    choices: tuple[str, ...] = ()
    # Written by the server, shown on the dashboard, never typed by the owner.
    # The phone line id is one: it only exists once the server has registered
    # the line, so a box to type it into would be a box nobody can fill.
    readonly: bool = False


CHANNEL_FIELDS: dict[str, tuple[FieldSpec, ...]] = {
    "email": (
        FieldSpec("host", "SMTP server", required=True),
        FieldSpec("port", "Port", kind="int", default=587),
        FieldSpec("username", "Username"),
        FieldSpec("password", "Password", secret=True),
        FieldSpec("from_address", "From address", kind="email", required=True),
        FieldSpec("from_name", "From name", default="Reminders"),
        FieldSpec("use_tls", "Secure connection", kind="bool", default=True),
    ),
    "whatsapp": (
        # The id Meta gives the number, not the number itself. It is what the
        # send URL is built from.
        FieldSpec("phone_number_id", "Phone number ID", required=True),
        # The number people actually see. Only shown on the dashboard.
        FieldSpec("display_number", "WhatsApp number", kind="phone"),
        # Templates are approved per business account, so the approval sync
        # needs this. Optional: without it only the older templates are used.
        FieldSpec("business_account_id", "WhatsApp Business Account ID"),
        FieldSpec("access_token", "Access token", secret=True, required=True),
        # Only needed if the owner points their own Meta app's webhook at us,
        # so a tapped "Done" button can be trusted.
        FieldSpec("app_secret", "App secret", secret=True),
        FieldSpec("verify_token", "Webhook verify token", secret=True),
    ),
    "call": (
        # The number that shows on Amma's phone when it rings.
        FieldSpec("from_number", "Caller number", kind="phone", required=True),
        # "platform": the platform's phone line, showing the caller number above.
        # "own": a line the clinic bought from its own carrier. The server
        # registers it with the call server on save (services/phone_lines.py).
        FieldSpec(
            "line", "Phone line", kind="choice", choices=("platform", "own"), default="platform"
        ),
        # The four things a carrier hands over. Only read when line is "own".
        FieldSpec("sip_address", "Carrier SIP address", kind="sip_host"),
        FieldSpec("sip_username", "SIP username"),
        FieldSpec("sip_password", "SIP password", secret=True),
        FieldSpec(
            "sip_transport", "Transport", kind="choice", choices=("udp", "tcp", "tls"), default="udp"
        ),
        # Filled in by the server once the line is registered.
        FieldSpec("outbound_trunk_id", "Phone line ID", readonly=True),
        FieldSpec("line_connected_at", "Connected at", readonly=True),
    ),
}

# host, or host:port. A carrier's page often writes "sip:host"; that prefix is
# dropped rather than refused, because it is the same address.
_SIP_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:\d{1,5})?$")

_CHANNEL_WORDS = {"email": "email", "whatsapp": "WhatsApp", "call": "calling"}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SettingsError(ValueError):
    """A value an owner typed that cannot be saved. The message is for them."""


def normalise_phone(raw: str | None) -> str | None:
    """
    A phone number in the "+<country><number>" shape carriers and Meta use.

    A bare ten-digit number is read as Indian, like everywhere else in the
    platform. Anything else keeps its digits and gets a "+" in front.
    """
    if raw is None:
        return None
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if not digits:
        return None
    if len(digits) == 10:
        digits = "91" + digits
    elif len(digits) == 11 and digits.startswith("0"):
        digits = "91" + digits[1:]
    return "+" + digits


def _clean(spec: FieldSpec, value: Any) -> Any:
    """Turn what came from the form into what is stored, or raise for the owner."""
    if value is None:
        return None
    if spec.kind == "bool":
        return bool(value)
    if spec.kind == "int":
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise SettingsError(f"{spec.label} must be a number.") from None
        if not 1 <= number <= 65535:
            raise SettingsError(f"{spec.label} must be between 1 and 65535.")
        return number

    text = str(value).strip()
    if not text:
        return None
    if spec.kind == "choice":
        text = text.lower()
        if text not in spec.choices:
            raise SettingsError(f"{spec.label} must be one of: {', '.join(spec.choices)}.")
        return text
    if spec.kind == "sip_host":
        if text.lower().startswith("sip:"):
            text = text[4:].strip()
        if not _SIP_HOST_RE.match(text):
            raise SettingsError(
                f"{text} is not a SIP address. It looks like sip.yourcarrier.in, "
                "or sip.yourcarrier.in:5060 with a port."
            )
        return text
    if spec.kind == "email" and not _EMAIL_RE.match(text):
        raise SettingsError(f"{text} is not an email address.")
    if spec.kind == "phone":
        phone = normalise_phone(text)
        if phone is None or not 9 <= len(phone) - 1 <= 15:
            raise SettingsError(f"{text} is not a phone number.")
        return phone
    if len(text) > 500:
        raise SettingsError(f"{spec.label} is too long.")
    return text


# ----------------------------------------------------------------
# Reading and writing a row
# ----------------------------------------------------------------


def _read_secrets(row: ChannelSetting) -> dict[str, str]:
    """Open the encrypted blob. Raises ValueError when it cannot be opened."""
    if not row.secrets_encrypted:
        return {}
    return json.loads(decrypt_token(row.secrets_encrypted))


def read_secrets(row: ChannelSetting) -> dict[str, str]:
    """
    The row's decrypted secrets, for server-side use only (the webhook needs
    an agent's app secret to check a signature). Never return these to a
    browser or write them to a log. Raises ValueError when unreadable.
    """
    return _read_secrets(row)


def apply_update(
    row: ChannelSetting,
    *,
    is_enabled: bool | None,
    values: dict[str, Any],
) -> None:
    """
    Merge what the owner typed into a row. Raises SettingsError for the owner.

    Secrets follow one rule: a blank secret means "keep the one already saved".
    That is what lets the form show an empty password box without wiping the
    password every time somebody fixes a typo in the host name.
    """
    specs = CHANNEL_FIELDS[row.channel]
    known = {spec.name for spec in specs}
    unknown = set(values) - known
    if unknown:
        raise SettingsError(
            f"{', '.join(sorted(unknown))} is not a {row.channel} setting."
        )
    server_only = [spec.label for spec in specs if spec.readonly and spec.name in values]
    if server_only:
        raise SettingsError(
            f"{', '.join(server_only)} is filled in by the server, not typed in."
        )

    try:
        secrets = _read_secrets(row)
    except ValueError:
        # The old secrets cannot be read. Saving new ones replaces them, which
        # is exactly how an owner recovers from a changed key.
        secrets = {}

    config = dict(row.config or {})

    for spec in specs:
        if spec.name not in values:
            continue
        cleaned = _clean(spec, values[spec.name])
        if spec.secret:
            if cleaned:
                secrets[spec.name] = cleaned
        elif cleaned is None:
            config.pop(spec.name, None)
        else:
            config[spec.name] = cleaned

    if is_enabled is not None:
        row.is_enabled = is_enabled

    if row.is_enabled:
        missing = [
            spec.label
            for spec in specs
            if spec.required
            and not (secrets.get(spec.name) if spec.secret else config.get(spec.name))
        ]
        if missing:
            raise SettingsError(
                f"To use your own {_CHANNEL_WORDS[row.channel]} details, "
                f"fill in: {', '.join(missing)}."
            )
        if row.channel == "call" and config.get("line") == "own":
            _check_own_line(config, secrets)

    row.config = config
    row.secrets_encrypted = encrypt_token(json.dumps(secrets)) if secrets else None
    if row.channel == "whatsapp":
        # Indexed copies for the webhook's "who owns this number?" lookup.
        row.phone_number_id = config.get("phone_number_id") or None
        row.business_account_id = config.get("business_account_id") or None


def _check_own_line(config: dict, secrets: dict) -> None:
    """
    A line from the clinic's own carrier needs an address, and a username and
    password that come as a pair.

    Some carriers recognise the server by its address and give no password at
    all, so neither is required on its own. But a username with no password is
    always a half-filled form, and it would only show up as a refused call at
    21:00.
    """
    if not config.get("sip_address"):
        raise SettingsError(
            "To use your own phone line, fill in: Carrier SIP address. "
            "Your carrier gives you this with the username and password."
        )
    has_user = bool(config.get("sip_username"))
    has_pass = bool(secrets.get("sip_password"))
    if has_user != has_pass:
        raise SettingsError(
            "Fill in both the SIP username and the SIP password, or leave both "
            "blank if your carrier does not use one."
        )


def public_view(channel: str, row: ChannelSetting | None) -> dict[str, Any]:
    """
    What the dashboard is allowed to see about one channel.

    Plain values come back as they are. Secrets come back only as "saved" or
    "not saved" — the value itself never leaves the server.
    """
    specs = CHANNEL_FIELDS[channel]
    config = dict(row.config or {}) if row else {}
    readable = True
    try:
        secrets = _read_secrets(row) if row else {}
    except ValueError:
        secrets, readable = {}, False

    values = {
        spec.name: config.get(spec.name, spec.default)
        for spec in specs
        if not spec.secret
    }
    secrets_saved = {
        spec.name: bool(secrets.get(spec.name)) for spec in specs if spec.secret
    }

    platform = platform_available(channel)
    using_own = bool(row and row.is_enabled)
    if using_own and not readable:
        status, note = "broken", _UNREADABLE
    elif using_own:
        # Saved is not the same as usable: an own phone line that the call
        # server has no record of would otherwise show a green "Using your
        # details" badge above reminders that cannot ring.
        problem = _from_agent(channel, config, secrets).reason
        status, note = ("broken", problem) if problem else ("own", None)
    elif platform:
        status, note = "platform", None
    else:
        status, note = "off", None

    return {
        "channel": channel,
        "is_enabled": bool(row and row.is_enabled),
        "values": values,
        "secrets_saved": secrets_saved,
        "status": status,
        "note": note,
        "platform_available": platform,
        "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
    }


_UNREADABLE = (
    "Your saved password or token can no longer be read by the server. "
    "Type it in again and save."
)

_LINE_NOT_CONNECTED = (
    "Your own phone line is saved but not connected to the call server, so "
    "reminder calls cannot ring. Press Save on Phone calls to connect it again."
)


# ----------------------------------------------------------------
# What a send actually uses
# ----------------------------------------------------------------


@dataclass(frozen=True)
class EmailSettings:
    host: str
    port: int
    username: str | None
    password: str | None
    from_address: str
    from_name: str
    use_tls: bool
    timeout: int
    source: str  # "agent" | "platform"


@dataclass(frozen=True)
class WhatsAppSettings:
    phone_number_id: str
    access_token: str
    api_version: str
    timeout: int
    cost_per_message: float
    source: str
    business_account_id: str = ""


@dataclass(frozen=True)
class CallSettings:
    trunk_id: str
    from_number: str | None
    source: str


@dataclass(frozen=True)
class Resolved:
    """The details one send should use, or why there are none."""

    settings: Any | None
    reason: str | None = None
    source: str | None = field(default=None)

    @property
    def ready(self) -> bool:
        return self.settings is not None


def platform_available(channel: str) -> bool:
    settings = get_settings()
    return {
        "email": settings.smtp_configured,
        "whatsapp": settings.whatsapp_configured,
        "call": settings.calling_configured,
    }.get(channel, False)


_NOT_CONFIGURED = {
    "email": "Email is not set up: add your mailbox in Agent config, "
    "or set SMTP_HOST / SMTP_FROM for the platform.",
    "whatsapp": "WhatsApp is not set up: add your WhatsApp number in Agent "
    "config, or set WHATSAPP_PHONE_NUMBER_ID / WHATSAPP_ACCESS_TOKEN.",
    "call": "Calling is not set up: no phone line (SIP_OUTBOUND_TRUNK_ID) "
    "exists yet.",
}


def _agent_row(agent: Any, channel: str) -> ChannelSetting | None:
    """The agent's enabled row for a channel, if it has one."""
    if agent is None:
        return None
    for row in getattr(agent, "channel_settings", None) or []:
        if row.channel == channel and row.is_enabled:
            return row
    return None


def agent_of(reminder: Any) -> Any:
    """The agent a reminder belongs to, without ever triggering a lazy load."""
    return getattr(reminder, "agent", None) if reminder is not None else None


def resolve(channel: str, agent: Any = None) -> Resolved:
    """Decide which details a send on this channel, for this agent, uses."""
    if channel not in CONFIGURABLE_CHANNELS:
        return Resolved(None, f"'{channel}' has no settings.")

    row = _agent_row(agent, channel)
    if row is not None:
        try:
            secrets = _read_secrets(row)
        except ValueError:
            logger.error(
                "channel_secrets_unreadable",
                agent_id=str(row.agent_id),
                channel=channel,
            )
            return Resolved(None, _UNREADABLE)
        # Never falls back to the platform when the agent's own details are
        # incomplete: the reason it carries is what the owner needs to read.
        return _from_agent(channel, dict(row.config or {}), secrets)

    return _from_platform(channel)


def _from_agent(channel: str, config: dict, secrets: dict) -> Resolved:
    settings = get_settings()

    if channel == "email":
        if not (config.get("host") and config.get("from_address")):
            return Resolved(None, "Your email details are missing the host or from address.")
        return Resolved(
            EmailSettings(
                host=config["host"],
                port=int(config.get("port") or 587),
                username=config.get("username") or None,
                password=secrets.get("password") or None,
                from_address=config["from_address"],
                from_name=config.get("from_name") or "Reminders",
                use_tls=bool(config.get("use_tls", True)),
                timeout=settings.SMTP_TIMEOUT_SECONDS,
                source="agent",
            ),
            source="agent",
        )

    if channel == "whatsapp":
        if not (config.get("phone_number_id") and secrets.get("access_token")):
            return Resolved(
                None, "Your WhatsApp details are missing the phone number id or access token."
            )
        return Resolved(
            WhatsAppSettings(
                phone_number_id=config["phone_number_id"],
                access_token=secrets["access_token"],
                api_version=settings.WHATSAPP_API_VERSION,
                timeout=settings.WHATSAPP_TIMEOUT_SECONDS,
                cost_per_message=settings.WHATSAPP_COST_PER_MESSAGE,
                source="agent",
                business_account_id=config.get("business_account_id") or "",
            ),
            source="agent",
        )

    # call
    if config.get("line") == "own":
        # The clinic's own line, registered by the server when it was saved.
        # Never falls back to the platform's line: a clinic that chose its own
        # carrier must not find its calls going out on someone else's.
        trunk = config.get("outbound_trunk_id")
        if not trunk:
            return Resolved(None, _LINE_NOT_CONNECTED)
        return Resolved(
            CallSettings(
                trunk_id=trunk,
                from_number=config.get("from_number") or None,
                source="agent",
            ),
            source="agent",
        )

    # The platform's line, showing the clinic's caller number. A phone line id
    # typed by hand before the server could register lines still wins here.
    trunk = config.get("outbound_trunk_id") or settings.SIP_OUTBOUND_TRUNK_ID
    if not trunk:
        return Resolved(
            None,
            "Your caller number is saved, but there is no phone line to call "
            "from yet (SIP_OUTBOUND_TRUNK_ID).",
        )
    return Resolved(
        CallSettings(
            trunk_id=trunk,
            from_number=config.get("from_number") or settings.SIP_FROM_NUMBER or None,
            source="agent",
        ),
        source="agent",
    )


def _from_platform(channel: str) -> Resolved:
    settings = get_settings()
    if not platform_available(channel):
        return Resolved(None, _NOT_CONFIGURED[channel])

    if channel == "email":
        built: Any = EmailSettings(
            host=settings.SMTP_HOST,
            port=settings.SMTP_PORT,
            username=settings.SMTP_USERNAME or None,
            password=settings.SMTP_PASSWORD or None,
            from_address=settings.SMTP_FROM,
            from_name=settings.SMTP_FROM_NAME,
            use_tls=settings.SMTP_USE_TLS,
            timeout=settings.SMTP_TIMEOUT_SECONDS,
            source="platform",
        )
    elif channel == "whatsapp":
        built = WhatsAppSettings(
            phone_number_id=settings.WHATSAPP_PHONE_NUMBER_ID,
            access_token=settings.WHATSAPP_ACCESS_TOKEN,
            api_version=settings.WHATSAPP_API_VERSION,
            timeout=settings.WHATSAPP_TIMEOUT_SECONDS,
            cost_per_message=settings.WHATSAPP_COST_PER_MESSAGE,
            business_account_id=settings.WHATSAPP_BUSINESS_ACCOUNT_ID,
            source="platform",
        )
    else:
        built = CallSettings(
            trunk_id=settings.SIP_OUTBOUND_TRUNK_ID,
            from_number=settings.SIP_FROM_NUMBER or None,
            source="platform",
        )
    return Resolved(built, source="platform")


# ----------------------------------------------------------------
# Webhook secrets
# ----------------------------------------------------------------


def webhook_secrets(rows: list[ChannelSetting]) -> tuple[list[str], list[str]]:
    """
    Every WhatsApp verify token and app secret Meta might sign with.

    The platform's own come first. Then any agent that pointed its own Meta app
    at our webhook. Without these, a "Done" tap on a message sent from a
    clinic's own number would be rejected as unsigned, and the reminder would
    carry on escalating to a phone call after Amma had already answered.
    """
    settings = get_settings()
    verify = [settings.WHATSAPP_VERIFY_TOKEN] if settings.WHATSAPP_VERIFY_TOKEN else []
    app = [settings.WHATSAPP_APP_SECRET] if settings.WHATSAPP_APP_SECRET else []
    for row in rows:
        if row.channel != "whatsapp" or not row.is_enabled:
            continue
        try:
            secrets = _read_secrets(row)
        except ValueError:
            continue
        if secrets.get("verify_token"):
            verify.append(secrets["verify_token"])
        if secrets.get("app_secret"):
            app.append(secrets["app_secret"])
    return verify, app
