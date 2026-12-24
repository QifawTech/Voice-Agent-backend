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
