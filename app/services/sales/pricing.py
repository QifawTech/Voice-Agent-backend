"""
Sales Assistant — the price a customer actually pays, worked out by code.

The problem: AI is bad at arithmetic and good at sounding sure
--------------------------------------------------------------
Priya asks for the price of a ₹4,800 saree in a "15% off" sale. An AI may say
₹4,000, or ₹4,080, or ₹4,800 "with 15% off", all with confidence. A wrong price
in writing is a promise the shop has to keep or argue about.

So prices are never worked out by the AI. This module takes the item's saved
price and the business's saved offers, and returns the exact figures:
original, discount, final, which offer, and until when. The AI only repeats
them, and outbound checks that it did (see guard.py).

Rules, chosen to be predictable for an owner:
  - Offers never stack. When several apply, the customer gets the one that
    gives the lowest price, and is told its name.
  - percent:     price × (1 − value/100)
    flat:        price − value, never below zero
    fixed_price: value, only if it is lower than the price
  - Money is rounded half-up to 2 decimals, the way a till would.
  - An item with no saved price has no price here either ("on request"); an
    offer cannot invent one.
  - An offer counts only while active and inside its start/end dates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
DISCOUNT_TYPES = ("percent", "flat", "fixed_price")


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class OfferRule:
    id: str
    name: str
    discount_type: str
    value: Decimal
    applies_to: dict
    starts_at: datetime | None
    ends_at: datetime | None
    is_active: bool = True

    def live(self, now: datetime) -> bool:
        if not self.is_active:
            return False
        if self.starts_at and now < self.starts_at:
            return False
        if self.ends_at and now >= self.ends_at:
            return False
        return True

    def covers(self, *, offering_id: str, category: str, kind: str) -> bool:
        target = self.applies_to or {}
        if target.get("all"):
            return True
        if offering_id in {str(x) for x in target.get("offering_ids") or []}:
            return True
        if category and category.casefold() in {str(c).casefold() for c in target.get("categories") or []}:
            return True
        if kind and kind.casefold() in {str(k).casefold() for k in target.get("kinds") or []}:
            return True
        return False


@dataclass(frozen=True)
class Quote:
    offering_id: str
    currency: str
    original: Decimal | None
    final: Decimal | None
    discount: Decimal
    offer_id: str | None = None
    offer_name: str | None = None
    offer_ends_at: datetime | None = None
    quantity: int = 1
    offer_type: str | None = None
    offer_value: Decimal | None = None

    @property
    def total(self) -> Decimal | None:
        return None if self.final is None else money(self.final * self.quantity)

    def as_fact(self) -> dict:
        """What the AI is given, and what the price guard checks against."""
        if self.final is None:
            return {"offering_id": self.offering_id, "price": "on request",
                    "note": "No price is saved for this. Do not quote one."}
        fact = {
            "offering_id": self.offering_id,
            "currency": self.currency,
            "original_price": str(self.original),
            "final_price": str(self.final),
        }
        if self.offer_id:
            fact.update(discount=str(self.discount), offer=self.offer_name,
                        offer_ends=self.offer_ends_at.date().isoformat() if self.offer_ends_at else None)
            if self.offer_type == "percent":
                fact["discount_percent"] = str(self.offer_value.normalize())
        if self.quantity != 1:
            fact.update(quantity=self.quantity, total=str(self.total))
        return fact


def apply_offer(price: Decimal, offer: OfferRule) -> Decimal:
    price = money(price)
    value = money(offer.value)
    if offer.discount_type == "percent":
        pct = min(max(value, Decimal(0)), Decimal(100))
        return money(price * (Decimal(100) - pct) / Decimal(100))
    if offer.discount_type == "flat":
        return max(money(price - value), Decimal("0.00"))
    if offer.discount_type == "fixed_price":
        return min(value, price)
    raise ValueError(f"Unknown discount type {offer.discount_type!r}")


def quote(
    *,
    offering_id: str,
    price,
    currency: str,
    category: str,
    kind: str,
    offers: list[OfferRule],
    now: datetime,
    quantity: int = 1,
) -> Quote:
    """The price of one item for one customer right now."""
    quantity = max(1, int(quantity))
    if price is None:
        return Quote(offering_id, currency, None, None, Decimal("0.00"), quantity=quantity)
    original = money(price)
    best: tuple[Decimal, OfferRule] | None = None
    for offer in offers:
        if not offer.live(now) or not offer.covers(offering_id=offering_id, category=category, kind=kind):
            continue
        final = apply_offer(original, offer)
        if final <= 0 < original:
            # An offer never makes something free. "₹5,000 off everything"
            # on a ₹4,000-a-month plan is almost always a mistake, and a
            # customer told "₹0" would hold the business to it.
            continue
        # Lowest price wins; on a tie, the offer that ends last, then by name,
        # so the same inputs always give the same answer.
        key = (final, -(offer.ends_at.timestamp() if offer.ends_at else float("inf")), offer.name)
        if best is None or key < (best[0], -(best[1].ends_at.timestamp() if best[1].ends_at else float("inf")), best[1].name):
            best = (final, offer)
    if best is None or best[0] >= original:
        return Quote(offering_id, currency, original, original, Decimal("0.00"), quantity=quantity)
    final, offer = best
    return Quote(
        offering_id, currency, original, final, money(original - final),
        offer_id=offer.id, offer_name=offer.name, offer_ends_at=offer.ends_at, quantity=quantity,
        offer_type=offer.discount_type, offer_value=money(offer.value),
    )
