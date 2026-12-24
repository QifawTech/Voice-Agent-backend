"""
Voice Agent Platform — Channel Registry

The set of channels the engine can drive, and the one place that decides which
of them can actually send today.

Phase 1 has one working channel. The other three are placeholders that report
themselves unconfigured, which is what lets a reminder be set up now with the
ladder it should really have — call, then WhatsApp, then email — and start
using the better rungs the moment they exist, without anybody editing their
reminders.

Replacing a placeholder is the whole of what phases 3 and 4 do here:

    phase 3   VoiceChannel    — LiveKit SIP outbound, in place of the stub  DONE
    phase 4   WhatsAppChannel — Meta Cloud API templates, in place of the stub  DONE

Both stubs are now real adapters, and the engine did not change for either —
which was the claim this interface was built to make. Both still report
themselves unconfigured until their credentials exist, so a platform waiting on
carrier KYC and Meta business verification behaves exactly as it did on day
one: the ladder skips the rungs it cannot use and the reminder arrives by
email, with a skipped delivery row saying why.

Only SMS remains a placeholder, and that one is deliberate rather than
pending. The plan drops SMS to avoid DLT registration with TRAI entirely.
"""

from app.services.channels.base import (
    Channel,
    SendResult,
    UnconfiguredChannel,
    readiness,
)
from app.services.channels.email import EmailChannel
from app.services.channels.sms import SmsChannel
from app.services.channels.voice import VoiceChannel
from app.services.channels.whatsapp import WhatsAppChannel

# Order matters only as documentation; a reminder's own channel_ladder decides
# what is tried and in what sequence.
CHANNEL_NAMES = ("call", "whatsapp", "email", "sms")


def build_channels() -> dict[str, Channel]:
    """
    The channel map the engine is constructed with.

    A function rather than a module-level dict so tests can build their own
    map — a fake email channel that records what it was asked to send proves
    the ladder without a mail server.
    """
    return {
        # Real since phase 3. Reports itself unconfigured, exactly as the stub
        # did, until SIP_OUTBOUND_TRUNK_ID is set.
        "call": VoiceChannel(),
        # Real since phase 4. Reports itself unconfigured, exactly as the stub
        # did, until WHATSAPP_PHONE_NUMBER_ID and WHATSAPP_ACCESS_TOKEN are set.
        "whatsapp": WhatsAppChannel(),
        "email": EmailChannel(),
        "sms": SmsChannel(),
    }


__all__ = [
    "Channel",
    "SendResult",
    "EmailChannel",
    "SmsChannel",
    "VoiceChannel",
    "WhatsAppChannel",
    "UnconfiguredChannel",
    "readiness",
    "CHANNEL_NAMES",
    "build_channels",
]
