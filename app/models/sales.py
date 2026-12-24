"""
Voice Agent Platform — Sales Assistant models (phase 1: the foundation)

The problem: a customer writes to a shop's WhatsApp at 11pm and nobody is
awake to answer. The Sales Assistant answers from the shop's own number. To do
that safely it has to remember four things, and each gets its own table:

    sales_settings        how this business wants to be represented
    sales_contacts        who wrote to this business
    sales_conversations   the one chat thread between them
    sales_messages        every message, both ways, with how far it got

Why these are not `people` and `reminders`
-------------------------------------------
A reminder recipient is someone the owner chose to remind, with quiet hours
and a consent record. A sales contact is a stranger who chose to write in.
Mixing them would put every enquiry into the reminder People list. It would
also let a STOP to one shop silence another business's reminders, which is
what the reminder STOP does today (see Product_SD/10_reminder_stop_isolation.md).
A sales opt-out lives on `sales_contacts`, keyed by (agent, customer number),
so it reaches exactly one business and one customer.

Nothing in these tables names an industry. What a business sells, which lead
details it wants and what its sales stages are called all live in
`sales_settings.config`, so a saree shop, a builder and a software agency run
on the same rows.
"""

import uuid
from datetime import datetime, timezone

from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSON, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- statuses
#
# Incoming messages: written by the webhook as `pending`, then handled by the
# sales worker. Postgres is the record of what still needs doing, so a crash
# between "Meta delivered it" and "we answered it" loses nothing.
INBOUND_PENDING = "pending"
INBOUND_PROCESSING = "processing"
# Decided, and waiting for the AI's answer. Kept in Postgres so a worker that
# dies while the AI is thinking leaves the message to be answered, not lost.
INBOUND_AWAITING_AI = "awaiting_ai"
INBOUND_PROCESSED = "processed"
INBOUND_IGNORED = "ignored"  # reactions, delivery noise: kept, never answered

# Outgoing messages. Every reply is written down BEFORE it is sent, and the
# status says exactly how far it got. See services/sales/outbound.py for why
# `sending` and `uncertain` exist and why neither is ever retried blindly.
OUT_QUEUED = "queued"
OUT_SENDING = "sending"
OUT_SENT = "sent"
OUT_DELIVERED = "delivered"
OUT_READ = "read"
OUT_FAILED = "failed"
OUT_UNCERTAIN = "uncertain"
# Written down, then withdrawn before it was handed to WhatsApp: the owner
# took the chat over while an automatic reply was waiting. Never sent.
OUT_CANCELLED = "cancelled"

# A later status may replace an earlier one, never the other way round: Meta's
# "delivered" can arrive after "read" and must not undo it.
OUT_STATUS_RANK = {
    OUT_QUEUED: 0,
    OUT_SENDING: 1,
    OUT_UNCERTAIN: 2,
    OUT_SENT: 3,
    OUT_DELIVERED: 4,
    OUT_READ: 5,
}

SENDERS = ("customer", "rule", "ai", "human", "system")


class SalesSettings(Base):
    """How one sales agent represents its business. One row per agent."""

    __tablename__ = "sales_settings"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Checked by services/sales/config.py (SalesConfig) on every save. One
    # validated JSON rather than forty columns, so a new setting is a code
    # change, not a migration — the same choice as agents.voice_config.
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )


class SalesContact(Base):
    """One customer of one business, identified by their WhatsApp number."""

    __tablename__ = "sales_contacts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    # Digits only, as Meta reports it ("919840000000").
    wa_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # The name on their WhatsApp profile. Theirs to change; shown, not trusted.
    profile_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    language: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # A simulator contact. Never sent to Meta, whatever else happens.
    is_simulated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # STOP from this customer to THIS business. Ends follow-ups and broadcasts
    # from this agent only.
    opted_out_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    opt_out_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Marketing permission, with where it came from. Phase 5 reads these.
    marketing_opt_in_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    marketing_opt_in_source: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # How this customer first reached the business: "campaign" (with which
    # one) or "direct". Written once, on their first message, and never
    # overwritten by a later campaign. None: they wrote before campaigns
    # existed and nobody knows.
    acquisition_source: Mapped[str | None] = mapped_column(String(20), nullable=True)
    acquisition_campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_campaigns.id", ondelete="SET NULL", use_alter=True,
                                       name="fk_sales_contacts_acquisition_campaign"),
        nullable=True,
    )
    acquired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("agent_id", "wa_id", name="uq_sales_contacts_agent_wa"),
    )


class SalesConversation(Base):
    """
    The one chat thread between a business and a customer.

    One per (agent, contact), like WhatsApp itself: Priya's chat with Kanchi
    Silks is a single thread whether she writes today or in March.
    """

    __tablename__ = "sales_conversations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sales_contacts.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The business number this chat happens on. Replies go out from it.
    phone_number_id: Mapped[str] = mapped_column(String(64), nullable=False)

    # "ai": the assistant answers. "human": the owner has taken over (phase 4).
    mode: Mapped[str] = mapped_column(String(10), default="ai", nullable=False)
    is_simulated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # The click-to-WhatsApp ad that brought them, exactly as Meta sent it.
    referral: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The campaign this visit belongs to: set when the customer arrives through
    # a live campaign, cleared when they come back after a long silence
    # without one. Its offers and instructions apply only while it is live.
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_campaigns.id", ondelete="SET NULL", use_alter=True,
                                       name="fk_sales_conversations_campaign"),
        nullable=True,
    )
    campaign_entered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # The 24-hour customer service window is measured from THEIR last message,
    # never ours: last_inbound_at is the clock.
    last_inbound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The last customer message the worker has finished with. "Is this a new
    # conversation?" is answered from this, not from last_inbound_at, which
    # the webhook moves before the worker has looked.
    last_processed_inbound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_outbound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    unread_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Phase 4: who took the chat over and when. `mode` says whether it is
    # still taken over; these say by whom, for the inbox and the history.
    taken_over_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    taken_over_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    # The lead the assistant writes this chat's details into. A customer can
    # have more than one lead (the owner may open a second opportunity), but
    # one chat feeds one lead at a time.
    lead_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="SET NULL", use_alter=True,
                                       name="fk_sales_conversations_lead"),
        nullable=True,
    )
    # Set when a person takes the chat over. Promotions (marketing follow-ups
    # and broadcasts) stay off for this customer until a person turns them
    # back on; handing the chat back to the AI does not (phase 5).
    promotions_paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    needs_attention: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    attention_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # A short, rule-built note of what happened before the recent messages the
    # AI reads in full. No AI writes it, so it cannot drift from the record.
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # TEMPORARY lead-field capture: the details the customer has told us,
    # checked against the business's lead fields. Phase 4 moves this into
    # proper lead records with stages, owners and history.
    captured_details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Questions the assistant could not answer and handed to the owner.
    open_questions: Mapped[list | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    contact = relationship("SalesContact", lazy="joined")

    __table_args__ = (
        UniqueConstraint("agent_id", "contact_id", name="uq_sales_conversations_agent_contact"),
        Index("ix_sales_conversations_agent_updated", "agent_id", "updated_at"),
    )


class SalesMessage(Base):
    """One message in a sales chat, in either direction."""

    __tablename__ = "sales_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # Denormalised from the conversation so every query can be scoped to one
    # business without a join, and a missing scope is easy to spot in review.
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sales_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )

    direction: Mapped[str] = mapped_column(String(3), nullable=False)  # "in" | "out"
    sender: Mapped[str] = mapped_column(String(10), nullable=False)  # see SENDERS
    # text | button | interactive | image | document | audio | video | sticker
    # | location | contacts | reaction | template | unsupported
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Anything kind-specific: the tapped button id, a media id, the ad referral.
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Meta's id. Unique, which is what makes a redelivered webhook harmless:
    # the second insert of the same id simply does nothing.
    wa_message_id: Mapped[str | None] = mapped_column(String(160), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)

    # Outgoing only: why this message exists ("welcome:<inbound id>"). Unique
    # per conversation, so handling the same customer message twice after a
    # crash cannot queue a second welcome.
    dedupe_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    reply_to_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Customer messages only: the campaign the chat was in when it arrived.
    # Replies are counted through reply_to_id.
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_campaigns.id", ondelete="SET NULL", use_alter=True,
                                       name="fk_sales_messages_campaign"),
        nullable=True,
    )

    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # When the customer sent it (Meta's timestamp), for incoming messages.
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processing_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sending_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("conversation_id", "dedupe_key", name="uq_sales_messages_dedupe"),
        Index("ix_sales_messages_conversation_created", "conversation_id", "created_at"),
        Index("ix_sales_messages_status", "direction", "status"),
        Index("ix_sales_messages_agent", "agent_id"),
        Index("ix_sales_messages_campaign", "agent_id", "campaign_id"),
    )


# ================================================================ phase 2


def _search_column():
    return mapped_column(TSVECTOR, Computed("to_tsvector('simple', search_text)", persisted=True))


class SalesOffering(Base):
    """
    Anything a business sells: a saree, a 2BHK flat, a website project, a
    course seat, a gym membership. `kind` is the business's own word for it.
    What makes one different from another (colour, location, duration) lives
    in `attributes`, under keys the business defined in its settings.
    """

    __tablename__ = "sales_offerings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    category: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    # None means "price on request": the assistant must not quote one.
    price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    price_unit: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    # None means stock is not tracked for this item.
    stock_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    attributes: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    link: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    search_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    search = _search_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("agent_id", "code", name="uq_sales_offerings_agent_code"),
        Index("ix_sales_offerings_agent", "agent_id", "is_active"),
        Index("ix_sales_offerings_search", "search", postgresql_using="gin"),
    )


class SalesKnowledge(Base):
    """One thing the business wants answered its way: an FAQ, a policy, its hours."""

    __tablename__ = "sales_knowledge"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(30), nullable=False, default="faq")
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    search_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    search = _search_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        Index("ix_sales_knowledge_agent", "agent_id", "is_active"),
        Index("ix_sales_knowledge_search", "search", postgresql_using="gin"),
    )


class SalesOffer(Base):
    """
    A discount. `applies_to` says to what: {"all": true}, or lists of
    offering ids, categories or kinds. Prices under it are always worked out
    by services/sales/pricing.py, never by the AI.
    """

    __tablename__ = "sales_offers"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    discount_type: Mapped[str] = mapped_column(String(20), nullable=False)  # percent | flat | fixed_price
    value: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    applies_to: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Only for customers who arrived through a live campaign that lists this
    # offer (phase 3). False: everyone gets it, as before.
    campaign_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (Index("ix_sales_offers_agent", "agent_id", "is_active"),)


class SalesMedia(Base):
    """
    An uploaded image or PDF. The bytes live in storage (local folder in
    development, S3 in production); this row says where, and caches the id
    Meta gave the file the last time it was uploaded for sending.
    """

    __tablename__ = "sales_media"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    offering_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_offerings.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # image | document
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(400), nullable=False)
    meta_media_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    meta_phone_number_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    meta_media_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)

    __table_args__ = (
        Index("ix_sales_media_agent", "agent_id"),
        Index("ix_sales_media_offering", "offering_id"),
    )


class SalesSavedMessage(Base):
    """
    A message the owner wrote once and the assistant sends word for word,
    with no AI: a welcome, a price list, a "visit us" note.

    `buttons` is a list of {"id", "title", "action"}. The id is made once and
    never changes, even when the owner renames the button, so a customer who
    taps a button in yesterday's message still gets the right answer.
    """

    __tablename__ = "sales_saved_messages"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    media_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_media.id", ondelete="SET NULL"), nullable=True
    )
    link_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    buttons: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (UniqueConstraint("agent_id", "name", name="uq_sales_saved_messages_agent_name"),)


# ================================================================ phase 3: campaigns
#
# The problem: Kanchi Silks runs a Diwali Instagram ad, a poster in the shop
# and a "new arrivals" post on its website. Customers from all three end up in
# the same WhatsApp chat. Without campaigns the owner cannot tell which one
# brought Priya, cannot greet ad customers with the ad's own offer, and cannot
# see which campaign is worth paying for again.
#
# A campaign is a named entry door with a short code ("DIW25"). Its WhatsApp
# link pre-fills a message containing the code, and its ad can be recognised
# from Meta's referral data. Every customer message that arrives through a
# door is written down as a touch, once, so redelivered webhooks cannot count
# twice and the first door a customer used is never overwritten.

CAMPAIGN_SOURCES = ("instagram_ad", "facebook_ad", "website", "poster", "social_post", "other")


class SalesCampaign(Base):
    """One campaign of one business. Nothing in it names an industry."""

    __tablename__ = "sales_campaigns"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Upper case, letters and digits ("DIW25"). Unique per business only: two
    # shops may both run "DIW25", and each only ever looks up its own.
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    # A key from the business's own list (SalesConfig.campaign_objectives).
    objective: Mapped[str] = mapped_column(String(40), nullable=False)
    # Where the campaign runs (CAMPAIGN_SOURCES) and the owner's own note.
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="other")
    source_detail: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    # Meta ad or post ids whose click-to-WhatsApp referral means this campaign.
    ad_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Kept forever once a customer has arrived through it, so history stays
    # true. Archived campaigns are hidden from the default list.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # What the customer's WhatsApp is pre-filled with. Always carries the code.
    prefilled_message: Mapped[str] = mapped_column(String(500), nullable=False)
    # The greeting for customers arriving through this campaign: a saved
    # message (with its buttons), else this text, else the business welcome.
    welcome_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    welcome_saved_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_saved_messages.id", ondelete="SET NULL"), nullable=True
    )
    # Ids of this business's offerings and offers. Checked on save; read with
    # the agent filter, so a stale id simply matches nothing.
    offering_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    offer_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # The owner's extra guidance for the AI. Sits below the hard rules.
    ai_instructions: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("agent_id", "code", name="uq_sales_campaigns_agent_code"),
        Index("ix_sales_campaigns_agent", "agent_id", "is_active"),
    )


class SalesCampaignTouch(Base):
    """
    One customer message that arrived through a campaign.

    Unique per message: Meta redelivering the same message, or a worker
    handling it twice after a crash, cannot write a second touch.
    """

    __tablename__ = "sales_campaign_touches"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    # No ON DELETE: a campaign with touches cannot be deleted, only archived.
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_campaigns.id"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_conversations.id", ondelete="CASCADE"), nullable=False
    )
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_messages.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    method: Mapped[str] = mapped_column(String(20), nullable=False)  # code | ad_referral
    matched: Mapped[str] = mapped_column(String(160), nullable=False)
    # The campaign's state when the customer wrote: live, not_started,
    # expired, inactive or archived. Only "live" changes the conversation.
    campaign_state: Mapped[str] = mapped_column(String(20), nullable=False)
    # A new entry through this campaign, not a repeat inside the same visit.
    counts_as_enquiry: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # The customer had never written to this business before this message.
    contact_was_new: Mapped[bool] = mapped_column(Boolean, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_sales_campaign_touches_campaign", "agent_id", "campaign_id", "at"),)


class SalesAttentionEvent(Base):
    """
    Each time a chat was handed to a person. `needs_attention` on the
    conversation only says "now"; this says "when, why, and during which
    campaign", so analytics can count it after the owner has dealt with it.
    """

    __tablename__ = "sales_attention_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_conversations.id", ondelete="CASCADE"), nullable=False
    )
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_campaigns.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_sales_attention_events_agent", "agent_id", "campaign_id", "at"),)


# ================================================================ phase 4: leads
#
# The problem: Priya asked about a maroon silk saree under ₹5,000 and said
# she would visit on Saturday. In phase 2 that lived in a loose JSON blob on
# the chat. The owner could not see "who is close to buying", could not move
# her along their own sales steps, and nothing recorded who changed what.
#
# A lead is one sales opportunity with one customer: what they want, how
# far along it is (the business's own stages), who is handling it, and a
# history of every change. Nothing here names an industry: the details are
# the business's own lead fields, the stages its own pipeline.

LEAD_CREATED_BY = ("auto", "owner", "backfill")
# Where a lead detail came from, weakest to strongest:
#   ai        the assistant's reading of what the customer said ("flat" ->
#             Apartment, "next Sunday" -> a date). Worth a look.
#   customer  the customer's own words, found as written in their message.
#   owner     set or confirmed by a person in the dashboard. The assistant
#             never overwrites it.
DETAIL_SOURCES = ("ai", "customer", "owner")
ESCALATION_REASONS = (
    "no_answer",          # the assistant did not have the answer
    "asked_for_person",   # the customer asked for a person, or a button said so
    "unverified_reply",   # the reply had claims the checks could not verify
    "prices_changed",     # prices changed while the assistant was answering
    "ai_unavailable",     # the AI was off, failed or over its daily cap
    "opted_out_support",  # an opted-out customer wrote in
    "setup_problem",      # a button points at something deleted, and similar
    "other",
)


class SalesLead(Base):
    """One sales opportunity with one customer of one business."""

    __tablename__ = "sales_leads"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_contacts.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_conversations.id", ondelete="CASCADE"), nullable=False
    )
    # A short name for the opportunity ("Maroon silk saree"). Optional.
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")

    # A key from the business's own pipeline, and that stage's kind at the
    # time (open | won | lost), so counts survive a renamed stage.
    stage: Mapped[str] = mapped_column(String(40), nullable=False)
    stage_kind: Mapped[str] = mapped_column(String(10), nullable=False, default="open")
    stage_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # {field key: {"value": ..., "source": ai|customer|owner, "at": iso,
    #  "message_id": str|None, "by": name|None}}. Keys are the business's
    # lead fields; values are checked against each field's type.
    fields: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Values the assistant read that disagree with something stronger (the
    # owner's confirmed value, or the customer's own words). Kept for the
    # owner to accept or ignore; never applied by themselves.
    suggestions: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Offering ids the customer asked about, in order. Read with the agent
    # filter, so a deleted offering simply drops out.
    offering_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # How this customer first ever reached the business is on the contact
    # (acquisition_*). These say which campaign brought THIS opportunity, and
    # the latest campaign the customer came through while it was open.
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="direct")  # campaign|direct
    first_campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_campaigns.id", ondelete="SET NULL"), nullable=True
    )
    current_campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_campaigns.id", ondelete="SET NULL"), nullable=True
    )

    assigned_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    created_by: Mapped[str] = mapped_column(String(10), nullable=False, default="auto")
    # A returning customer: their earlier opportunity was already closed.
    previous_lead_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="SET NULL"), nullable=True
    )
    is_returning: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    last_interaction_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # First moment every "required to qualify" field had a value.
    qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Conversion: only ever set by a person (or, later, a connected system).
    won_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    won_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    # The amount the owner says the sale was worth. Optional, never estimated.
    won_value: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    won_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    lost_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lost_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        Index("ix_sales_leads_agent_stage", "agent_id", "stage_kind", "stage"),
        Index("ix_sales_leads_agent_created", "agent_id", "created_at"),
        Index("ix_sales_leads_contact", "agent_id", "contact_id"),
        # At most one automatically opened, still-open lead per customer. A
        # second message, a redelivered webhook or two workers can never open
        # a duplicate. The owner may still open more by hand.
        Index("uq_sales_leads_one_open_auto", "agent_id", "contact_id", unique=True,
              postgresql_where="closed_at IS NULL AND created_by IN ('auto', 'backfill')"),
    )


class SalesLeadActivity(Base):
    """One thing that happened to a lead. Append-only: the lead's history."""

    __tablename__ = "sales_lead_activities"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="CASCADE"), nullable=False
    )
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # ai | rule | owner | customer | system
    actor: Mapped[str] = mapped_column(String(10), nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    actor_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # created | detail | suggestion | stage | qualified | interest | campaign
    # | assigned | note | escalated | resolved | taken_over | resumed | won
    # | lost | reopened | migrated
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    __table_args__ = (Index("ix_sales_lead_activities_lead", "lead_id", "at"),)


class SalesEscalation(Base):
    """
    A question the assistant passed to a person, until someone resolves it.

    The same unresolved question asked again is the same escalation (its
    count goes up), so the owner is told once, not once per message.
    """

    __tablename__ = "sales_escalations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_conversations.id", ondelete="CASCADE"), nullable=False
    )
    lead_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="SET NULL"), nullable=True
    )
    question: Mapped[str] = mapped_column(Text, nullable=False)
    reason_code: Mapped[str] = mapped_column(String(30), nullable=False, default="other")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # What makes two escalations "the same issue": the reason and the
    # question, normalised. Unique among OPEN ones of a chat.
    dedupe_key: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="open")  # open | resolved
    times_raised: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    first_raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The owner notification: claimed before sending, so it goes at most once.
    notify_status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notify_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_by_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    resolution_note: Mapped[str] = mapped_column(Text, nullable=False, default="")

    __table_args__ = (
        Index("ix_sales_escalations_agent", "agent_id", "status", "last_raised_at"),
        Index("uq_sales_escalations_open", "conversation_id", "dedupe_key", unique=True,
              postgresql_where="status = 'open'"),
    )


class SalesNote(Base):
    """An internal note on a chat (and its lead). Never sent to the customer."""

    __tablename__ = "sales_notes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_conversations.id", ondelete="CASCADE"), nullable=False
    )
    lead_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sales_leads.id", ondelete="SET NULL"), nullable=True
    )
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    author_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)

    __table_args__ = (Index("ix_sales_notes_conversation", "conversation_id", "created_at"),)
