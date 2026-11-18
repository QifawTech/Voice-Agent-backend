"""
Voice Agent Platform — Vasool Schemas (phase 5)

Validation that refuses a setup mistake at the moment it is made, rather than
at 11:00 on the 5th when thirty customers get the wrong message.

The rules worth knowing about are all in one direction: this is a product that
contacts third parties about money on a business's behalf, and almost every
check below exists because getting it wrong gets the platform's sending number
reported.
"""

from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.models.chase_policy import TONES
from app.models.invoice import INVOICE_STATUSES
from app.services.timekeeping import UnknownTimezone, validate_timezone

# Channels a chase step may use. SMS is absent because the plan drops it
# rather than take on DLT registration with TRAI.
CHASE_CHANNELS = ("call", "whatsapp", "email")


# ---------------------------------------------------------------- customers


class CustomerCreate(BaseModel):
    """
    One customer, and optionally the standing arrangement with them.

    `consent_confirmed` is the compliance gate from the build plan: "These are
    my own customers, and I have an existing business relationship with each
    of them." It is not decoration. A business uploading a bought list is how
    the shared WhatsApp sender gets reported, and that takes every other
    business on the platform down with it.
    """

    name: str = Field(min_length=1, max_length=255)
    phone: str | None = Field(default=None, max_length=20)
    whatsapp: str | None = Field(default=None, max_length=20)
    email: EmailStr | None = None

    language: str = Field(default="english", max_length=10)
    timezone: str = Field(default="Asia/Kolkata", max_length=64)

    billing_amount: Decimal | None = Field(default=None, gt=0, le=10_000_000)
    billing_day: int | None = Field(default=None, ge=1, le=31)
    billing_label: str | None = Field(default=None, max_length=255)
    notes: str | None = None

    consent_confirmed: bool = Field(
        default=False,
        description=(
            "Confirmation that this is an existing customer of this business."
        ),
    )

    @field_validator("timezone")
    @classmethod
    def real_timezone(cls, v: str) -> str:
        try:
            return validate_timezone(v)
        except UnknownTimezone as exc:
            raise ValueError(str(exc)) from exc

    @model_validator(mode="after")
    def reachable_and_consented(self):
        if not (self.phone or self.whatsapp or self.email):
            raise ValueError(
                "This customer needs at least one of phone, WhatsApp or email "
                "— otherwise no reminder can ever reach them."
            )
        if not self.consent_confirmed:
            raise ValueError(
                "Confirm that this is an existing customer of yours before "
                "adding them. This platform does not chase strangers."
            )
        # Half a standing arrangement is the dangerous shape: an amount with no
        # day never bills, and a day with no amount bills zero. Both look
        # configured on screen.
        if (self.billing_amount is None) != (self.billing_day is None):
            raise ValueError(
                "A standing arrangement needs both an amount and a day of the "
                "month. Leave both empty for one-off invoices only."
            )
        return self


class CustomerUpdate(BaseModel):
    """
    Correcting a customer afterwards.

    No `consent_confirmed` and no `opted_out_at`, for the same reasons as
    people: consent is a record of something that happened, and someone who
    said STOP stays stopped.
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)
    phone: str | None = Field(default=None, max_length=20)
    whatsapp: str | None = Field(default=None, max_length=20)
    email: EmailStr | None = None
    language: str | None = Field(default=None, max_length=10)
    timezone: str | None = Field(default=None, max_length=64)

    billing_amount: Decimal | None = Field(default=None, gt=0, le=10_000_000)
    billing_day: int | None = Field(default=None, ge=1, le=31)
    billing_label: str | None = Field(default=None, max_length=255)
    notes: str | None = None

    @field_validator("timezone")
    @classmethod
    def real_timezone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        try:
            return validate_timezone(v)
        except UnknownTimezone as exc:
            raise ValueError(str(exc)) from exc


class CustomerOut(BaseModel):
    id: str
    name: str
    phone: str | None
    whatsapp: str | None
    email: str | None
    language: str
    timezone: str
    billing_amount: Decimal | None
    billing_day: int | None
    billing_label: str | None
    notes: str | None
    archived_at: datetime | None
    opted_out_at: datetime | None
    opt_out_reason: str | None
    outstanding: Decimal = Decimal("0")
    open_invoices: int = 0


class CustomerImportRow(BaseModel):
    """One pasted spreadsheet row, before it is a customer."""

    name: str = Field(min_length=1, max_length=255)
    phone: str | None = Field(default=None, max_length=20)
    email: EmailStr | None = None
    language: str = Field(default="english", max_length=10)
    billing_amount: Decimal | None = Field(default=None, gt=0, le=10_000_000)
    billing_day: int | None = Field(default=None, ge=1, le=31)


class CustomerImport(BaseModel):
    """
    Paste-from-Excel.

    Every Indian small business already keeps this list in a spreadsheet, and
    a form that takes one customer at a time is a form abandoned at number
    seven. The consent confirmation covers the whole batch, which is why it is
    here and not on each row.
    """

    rows: list[CustomerImportRow] = Field(min_length=1, max_length=500)
    consent_confirmed: bool = False

    @model_validator(mode="after")
    def consented(self):
        if not self.consent_confirmed:
            raise ValueError(
                "Confirm that these are all existing customers of yours "
                "before importing them."
            )
        return self


class ImportResult(BaseModel):
    """
    What an import did, including what it refused.

    Duplicates are reported rather than silently merged or silently added. Two
    rows for Kumar means two invoices and two chases every month, and he will
    tell the owner about it in a way nobody enjoys.
    """

    added: int
    duplicates: list[str]
    rejected: list[dict]


# ---------------------------------------------------------------- invoices


class InvoiceCreate(BaseModel):
    """A one-off invoice, for irregular work."""

    customer_id: str
    amount: Decimal = Field(gt=0, le=10_000_000)
    due_on: date
    issued_on: date | None = None
    number: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=255)
    notes: str | None = None

    @model_validator(mode="after")
    def dates_make_sense(self):
        issued = self.issued_on or date.today()
        if self.due_on < issued:
            raise ValueError(
                "An invoice cannot be due before it was issued."
            )
        return self


class InvoiceOut(BaseModel):
    id: str
    number: str
    description: str | None
    customer_id: str
    customer_name: str
    amount: Decimal
    paid_amount: Decimal | None
    outstanding: Decimal
    issued_on: date
    due_on: date
    status: str
    days_overdue: int
    paid_at: datetime | None
    payment_ref: str | None
    payment_link_url: str | None
    customer_says_paid_at: datetime | None
    chase_steps_left: int


class MarkPaid(BaseModel):
    """
    The owner confirming money arrived.

    `amount` is optional because the common case is the whole thing. When it
    is less, the invoice becomes partly paid and the chase continues asking
    for the balance rather than for the original figure.
    """

    amount: Decimal | None = Field(default=None, gt=0, le=10_000_000)
    payment_ref: str | None = Field(default=None, max_length=255)


class InvoiceStatusChange(BaseModel):
    status: str
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("status")
    @classmethod
    def settled_only(cls, v: str) -> str:
        allowed = {"written_off", "disputed"}
        if v not in allowed:
            raise ValueError(
                f"Status must be one of {sorted(allowed)}. "
                f"Use the paid route to record a payment."
            )
        if v not in INVOICE_STATUSES:
            raise ValueError(f"Unknown status '{v}'.")
        return v


# ---------------------------------------------------------------- chase policy


class ChaseStepIn(BaseModel):
    offset_days: int = Field(ge=-60, le=180)
    tone: str
    channels: list[str] = Field(min_length=1, max_length=4)

    @field_validator("tone")
    @classmethod
    def known_tone(cls, v: str) -> str:
        if v not in TONES:
            raise ValueError(f"Tone must be one of {list(TONES)}.")
        return v

    @field_validator("channels")
    @classmethod
    def known_channels(cls, v: list[str]) -> list[str]:
        for channel in v:
            if channel not in CHASE_CHANNELS:
                raise ValueError(
                    f"'{channel}' is not a channel a chase can use. "
                    f"Choose from {list(CHASE_CHANNELS)}."
                )
        return v


class ChasePolicyIn(BaseModel):
    name: str = Field(default="Default", max_length=100)
    steps: list[ChaseStepIn] = Field(min_length=1, max_length=8)
    stop_after_days: int = Field(default=14, ge=1, le=180)

    @model_validator(mode="after")
    def ladder_is_sane(self):
        offsets = [s.offset_days for s in self.steps]
        if len(set(offsets)) != len(offsets):
            raise ValueError(
                "Two steps fall on the same day. The customer would get both "
                "messages in the same minute."
            )
        if any(o > self.stop_after_days for o in offsets):
            raise ValueError(
                "A step falls after chasing is set to stop, so it would never "
                "be sent. Move the step or raise the stop day."
            )
        # Temperature must only ever rise. A firm message followed by a
        # friendly one reads as a mistake, and a firm one sent early is what
        # gets a sender reported.
        order = {tone: i for i, tone in enumerate(TONES)}
        heat = [order[s.tone] for s in sorted(self.steps, key=lambda s: s.offset_days)]
        if heat != sorted(heat):
            raise ValueError(
                "The steps get friendlier as they go. Tone may stay the same "
                "or harden, never soften."
            )
        return self


class ChasePolicyOut(BaseModel):
    id: str
    name: str
    steps: list[dict]
    stop_after_days: int


# ---------------------------------------------------------------- dashboard


class AgeingBucket(BaseModel):
    key: str
    label: str
    amount: Decimal
    customers: int
    invoices: int


class OutstandingSummary(BaseModel):
    """
    The owner's screen. This is the product.

    The pile of money he had written off, with a number next to it — split by
    how late it is, because ₹8,000 owed for forty days is a different problem
    from ₹46,000 that is not due yet.
    """

    total_outstanding: Decimal
    # Customers who owe something right now.
    total_customers: int
    # Everyone on the roster, owing or not. The two differ on the best day
    # this product has: everything collected, nobody owing. Without this the
    # screen cannot tell "nothing owed because they all paid" from "nothing
    # owed because you have not added anyone", and shows the beginner's empty
    # state to a business that has just been paid in full.
    roster_customers: int
    buckets: list[AgeingBucket]
    collected_this_month: Decimal
    opted_out_customers: int
    says_paid_unconfirmed: int
