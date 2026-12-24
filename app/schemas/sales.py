"""Request and response shapes for the Sales Assistant routes."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


class SalesSettingsView(BaseModel):
    agent_id: UUID
    config: dict
    # Whether the business's own WhatsApp number is connected, and why not.
    whatsapp_ready: bool
    whatsapp_reason: str | None = None


class SalesSettingsUpdate(BaseModel):
    config: dict


class ApplyPreset(BaseModel):
    preset: str = Field(min_length=1, max_length=60)


class PresetView(BaseModel):
    id: str
    title: str
    for_: str = Field(alias="for")

    model_config = {"populate_by_name": True}


class ConversationView(BaseModel):
    id: UUID
    contact_id: UUID
    customer_number: str
    customer_name: str | None
    mode: str
    is_simulated: bool
    opted_out: bool
    needs_attention: bool
    attention_reason: str | None
    unread_count: int
    last_inbound_at: datetime | None
    last_outbound_at: datetime | None
    window_open: bool
    updated_at: datetime
    # Phase 3: the campaign of the current visit, and how the customer first
    # reached the business ("campaign", "direct", or None if not known).
    campaign_id: UUID | None = None
    campaign_name: str | None = None
    acquisition_source: str | None = None
    acquisition_campaign_id: UUID | None = None


class MessageView(BaseModel):
    id: UUID
    direction: str
    sender: str
    kind: str
    body: str | None
    status: str
    error: str | None
    created_at: datetime
    sent_at: datetime | None
    delivered_at: datetime | None
    read_at: datetime | None
    # For drawing it like WhatsApp: its buttons, file, saved-message name,
    # the button the customer tapped, and the facts behind an AI reply.
    buttons: list[dict] = Field(default_factory=list)
    media: dict | None = None
    saved_message_name: str | None = None
    tapped_button_id: str | None = None
    facts: list[dict] = Field(default_factory=list)


class SimulateRequest(BaseModel):
    """One message from a pretend customer, run through the real pipeline."""

    text: str | None = Field(default=None, max_length=4096)
    # A tapped reply button, as WhatsApp would report it.
    button_id: str | None = Field(default=None, max_length=256)
    button_title: str | None = Field(default=None, max_length=20)
    # Which pretend customer: digits only. Use a new one for a fresh chat.
    customer: str = Field(default="1", max_length=12)
    customer_name: str | None = Field(default="Test customer", max_length=60)
    # Pretend the customer tapped a click-to-WhatsApp ad: the ad or post id
    # Meta would put in the message's referral (phase 3, campaigns).
    ad_id: str | None = Field(default=None, max_length=100)

    @field_validator("customer")
    @classmethod
    def _digits(cls, v: str) -> str:
        v = v.strip()
        if not v.isdigit():
            raise ValueError("customer must be digits only, e.g. 1 or 2.")
        return v


class SimulateResult(BaseModel):
    conversation_id: UUID
    replies: list[MessageView]
    needs_attention: bool
    attention_reason: str | None
    opted_out: bool
    # What happened inside, so an owner can see why a reply was what it was.
    ai_used: bool = False
    escalated: bool = False
    captured_details: dict | None = None
    open_questions: list[dict] = Field(default_factory=list)
    context_source: str | None = None
    note: str = "Simulated. Nothing was sent to WhatsApp."


# ---------------------------------------------------------------- phase 2


class OfferingIn(BaseModel):
    kind: str | None = Field(default=None, max_length=40)
    code: str | None = Field(default=None, max_length=80)
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    category: str = Field(default="", max_length=120)
    price: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    price_unit: str = Field(default="", max_length=40)
    stock_qty: int | None = Field(default=None, ge=0)
    is_available: bool = True
    attributes: dict = Field(default_factory=dict)
    link: str = Field(default="", max_length=500)
    is_active: bool = True


class OfferingView(OfferingIn):
    id: UUID
    kind: str
    photo_count: int = 0
    # The price a customer pays right now, after the best live offer.
    final_price: Decimal | None = None
    offer_name: str | None = None
    updated_at: datetime


class ImportResult(BaseModel):
    created: int
    updated: int
    saved: bool
    errors: list[dict]
    unknown_columns: list[str]


class KnowledgeIn(BaseModel):
    kind: str = Field(default="faq", max_length=30)
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=5000)
    is_active: bool = True


class KnowledgeView(KnowledgeIn):
    id: UUID
    updated_at: datetime


class OfferIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    discount_type: str = Field(pattern="^(percent|flat|fixed_price)$")
    value: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    applies_to: dict = Field(default_factory=lambda: {"all": True})
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    is_active: bool = True
    # Only for customers who came through a live campaign listing this offer.
    campaign_only: bool = False


class OfferView(OfferIn):
    id: UUID
    live_now: bool
    updated_at: datetime


class MediaView(BaseModel):
    id: UUID
    kind: str
    filename: str
    mime_type: str
    size_bytes: int
    offering_id: UUID | None
    created_at: datetime


class SavedMessageView(BaseModel):
    id: UUID
    name: str
    body: str
    media_id: UUID | None
    link_url: str
    buttons: list[dict]
    updated_at: datetime


class SavedMessagePreview(BaseModel):
    kind: str
    text: str | None
    buttons: list[dict]
    media: dict | None
    wire: dict


# ---------------------------------------------------------------- phase 3: campaigns


class CampaignIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=2000)
    code: str = Field(min_length=3, max_length=20)
    objective: str = Field(min_length=1, max_length=40)
    source: str = Field(default="other", max_length=40)
    source_detail: str = Field(default="", max_length=300)
    ad_ids: list[str] = Field(default_factory=list, max_length=50)
    starts_at: datetime
    ends_at: datetime
    is_active: bool = True
    prefilled_message: str = Field(min_length=1, max_length=480)
    welcome_text: str = Field(default="", max_length=1024)
    welcome_saved_message_id: UUID | None = None
    offering_ids: list[UUID] = Field(default_factory=list, max_length=50)
    offer_ids: list[UUID] = Field(default_factory=list, max_length=20)
    ai_instructions: str = Field(default="", max_length=2000)


class CampaignView(BaseModel):
    id: UUID
    name: str
    description: str
    code: str
    objective: str
    objective_label: str
    source: str
    source_detail: str
    ad_ids: list[str]
    starts_at: datetime
    ends_at: datetime
    is_active: bool
    archived_at: datetime | None
    state: str  # live | not_started | expired | inactive | archived
    prefilled_message: str
    welcome_text: str
    welcome_saved_message_id: UUID | None
    offering_ids: list[UUID]
    offer_ids: list[UUID]
    ai_instructions: str
    enquiries: int = 0
    created_at: datetime
    updated_at: datetime


class CampaignLink(BaseModel):
    ready: bool
    reason: str | None = None
    number: str | None = None
    prefilled_text: str
    url: str | None = None


class CampaignStats(BaseModel):
    campaign_id: UUID | None
    name: str
    code: str | None
    state: str | None
    enquiries: int
    unique_customers: int
    new_customers: int
    returning_customers: int
    engaged_conversations: int
    messages_from_customers: int
    replies_sent: int
    needed_human: int
    ignored_arrivals: int


class CampaignAnalytics(BaseModel):
    since: datetime | None
    until: datetime | None
    definitions: dict[str, str]
    campaigns: list[CampaignStats]
    not_from_campaigns: CampaignStats
    note: str
