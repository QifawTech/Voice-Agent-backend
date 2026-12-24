"""
Voice Agent Platform — Channel Setting Model

The problem: every reminder used to go out from the platform's own number and
the platform's own mailbox.

A clinic sending Amma her 9pm tablet reminder wants it to arrive from the
clinic — its WhatsApp number, its email address, its phone number on her
screen. A message from an unknown platform number is a message she ignores.
So each agent can now carry its own sending details, one row per channel.

What is stored, and how
-----------------------
Two kinds of value live in a row, and they are kept apart on purpose:

    config              plain JSON. Things that are fine to show back on the
                        screen: the SMTP host, the "from" address, the WhatsApp
                        phone number id, the caller number.

    secrets_encrypted   one encrypted blob. Passwords and tokens: the SMTP
                        password, the WhatsApp access token, the app secret.
                        Encrypted with the same key the restaurant API tokens
                        use (services/security.py). Never sent back to the
                        browser — the API only says whether one is saved.

Keeping secrets in one blob rather than one encrypted column each means adding
a new secret field is a code change, not a migration.

What happens when a row is missing
----------------------------------
Nothing changes. An agent with no row for a channel keeps using the platform's
settings from `.env`, exactly as before this table existed. A row that is
switched off (`is_enabled = false`) behaves the same as no row, so an owner
can go back to the platform number without losing what they typed.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# The channels an owner can bring their own details for. SMS is left out on
# purpose: the plan drops it to avoid DLT registration entirely.
CONFIGURABLE_CHANNELS = ("email", "whatsapp", "call")


class ChannelSetting(Base):
    """One agent's own sending details for one channel."""

    __tablename__ = "agent_channel_settings"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )

    # "email" | "whatsapp" | "call". A plain string for the same reason
    # agents.type is: a new channel should be a code change, not a migration.
    channel: Mapped[str] = mapped_column(String(20), nullable=False)

    # Off means "use the platform's settings", without throwing away what was
    # typed in.
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Non-secret values. Safe to show on screen.
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    # Fernet ciphertext of a JSON object of the secret values. Never returned.
    secrets_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)

    # WhatsApp only: copies of config["phone_number_id"] and
    # config["business_account_id"], kept in step by apply_update(). They exist
    # so the webhook can answer "which business owns this number?" with an
    # indexed lookup instead of reading every row's JSON, and can check that a
    # message really came from that business's WhatsApp account.
    phone_number_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    business_account_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    agent = relationship("Agent", back_populates="channel_settings")

    __table_args__ = (
        # One row per channel per agent. The API upserts against this.
        UniqueConstraint("agent_id", "channel", name="uq_agent_channel_settings"),
    )

    def __repr__(self) -> str:
        return f"<ChannelSetting(agent_id={self.agent_id}, channel='{self.channel}')>"
