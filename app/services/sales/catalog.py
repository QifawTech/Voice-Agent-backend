"""
Sales Assistant — finding what a business sells, and what it has said.

The problem: "blue silk saree under 5000" and "2BHK in Velachery under 80 lakh"
---------------------------------------------------------------------------
Both are the same question in a different industry: some words, a budget, and
maybe a property of the item. The answer must be real rows with real prices,
never "something like that".

So:
  - Words are matched with Postgres full-text search ('simple' configuration:
    no English-only stemming, so Tamil and Tanglish words match as typed),
    falling back to a plain "contains" match when full-text finds nothing.
  - Budgets are compared with the FINAL price from pricing.py, after offers,
    because that is what the customer will pay.
  - Attribute filters use the keys the business defined ("colour",
    "location", "duration"), never keys this code knows about.

Every function takes the agent id as an argument, and every query filters by
it. The AI never supplies it: tools.py fixes it in code.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, or_, select

from app.models.sales import SalesKnowledge, SalesOffer, SalesOffering
from app.services.sales.config import SalesConfig
from app.services.sales.pricing import OfferRule, Quote, quote

MAX_RESULTS = 8
CSV_MAX_ROWS = 5000
CSV_MAX_BYTES = 2 * 1024 * 1024
CORE_COLUMNS = (
    "code", "name", "kind", "category", "description", "price", "currency",
    "price_unit", "stock_qty", "is_available", "link",
)


# ---------------------------------------------------------------- search text


def offering_search_text(o: SalesOffering) -> str:
    parts = [o.name, o.kind, o.category, o.code or "", o.description]
    for key, value in (o.attributes or {}).items():
        parts.append(f"{key.replace('_', ' ')} {value}")
    return " ".join(str(p) for p in parts if p)[:20000]


def knowledge_search_text(k: SalesKnowledge) -> str:
    return f"{k.kind} {k.title} {k.body}"[:20000]


# Words that say nothing about WHAT is wanted. Without this, "delivery to
# Madurai" matched a saved answer only because both contain "to", and the
# assistant would have treated an unknown question as answered. English, and
# the Tanglish fillers customers here actually type.
STOP_WORDS = frozenset("""
a an and any are as at be by can could do does for from get got have has how i if in is it its me my
need no not of on or our please pls show some tell than that the there this to under upto up want was
we what when where which who why will with within would you your yours below above about more less
much many price cost rate available one ones like also just only very really kindly sir madam hi hello
irukka irukaa iruka venum vendum evlo evvalavu enna epdi enga ku la ah um ga da pa nu thaan than
""".split())


def _keywords(text: str | None) -> list[str]:
    words = []
    for raw in (text or "").replace(",", " ").split():
        w = "".join(ch for ch in raw if ch.isalnum() or ch in "-_").strip("-_").casefold()
        if len(w) >= 2 and w not in STOP_WORDS and w not in words:
            words.append(w)
    return words[:12]


def _fts_and(column, words: list[str]):
    # Every word must match (as a prefix).
    query = func.to_tsquery("simple", " & ".join(f"{w}:*" for w in words))
    return column.op("@@")(query), func.ts_rank(column, query)


def _fts_or(column, words: list[str]):
    # Any word may match; rows matching more words rank higher.
    query = func.to_tsquery("simple", " | ".join(f"{w}:*" for w in words))
    return column.op("@@")(query), func.ts_rank(column, query)


# ---------------------------------------------------------------- offers


async def live_offers(db, agent_id, campaign=None) -> list[OfferRule]:
    """
    The offers that may apply to this customer.

    An everyday offer applies to everyone. A campaign-only offer applies only
    when `campaign` (a live CampaignContext from campaigns.py) lists it, and
    then only inside BOTH date ranges: Priya cannot keep the Diwali price a
    day after the Diwali campaign ends, even if the offer itself runs longer.
    With no campaign, campaign-only offers do not exist for this customer.
    """
    rows = (
        await db.execute(
            select(SalesOffer).where(SalesOffer.agent_id == agent_id, SalesOffer.is_active.is_(True))
        )
    ).scalars().all()
    out = []
    for r in rows:
        starts, ends = r.starts_at, r.ends_at
        if r.campaign_only:
            if campaign is None or str(r.id) not in campaign.offer_ids:
                continue
            starts = max(starts, campaign.starts_at) if starts else campaign.starts_at
            ends = min(ends, campaign.ends_at) if ends else campaign.ends_at
        out.append(OfferRule(id=str(r.id), name=r.name, discount_type=r.discount_type, value=r.value,
                             applies_to=r.applies_to or {}, starts_at=starts, ends_at=ends,
                             is_active=r.is_active))
    return out


def quote_for(o: SalesOffering, offers: list[OfferRule], now: datetime, quantity: int = 1) -> Quote:
    return quote(offering_id=str(o.id), price=o.price, currency=o.currency, category=o.category,
                 kind=o.kind, offers=offers, now=now, quantity=quantity)


def availability(o: SalesOffering) -> str:
    if not o.is_active or not o.is_available:
        return "not available"
    if o.stock_qty is None:
        return "available"
    if o.stock_qty <= 0:
        return "out of stock"
    return f"in stock ({o.stock_qty})"


def offering_fact(o: SalesOffering, q: Quote, *, detail: bool = False) -> dict:
    """One item as the AI sees it. Only saved values; nothing inferred."""
    fact = {
        "id": str(o.id),
        "name": o.name,
        "kind": o.kind,
        "category": o.category,
        "availability": availability(o),
        **{k: v for k, v in q.as_fact().items() if k != "offering_id"},
    }
    if o.price_unit:
        fact["price_unit"] = o.price_unit
    if o.attributes:
        fact["attributes"] = o.attributes
    if detail:
        fact["description"] = o.description[:1500]
        if o.link:
            fact["link"] = o.link
    return fact


# ---------------------------------------------------------------- search


@dataclass
class SearchResult:
    items: list[dict] = field(default_factory=list)
    note: str = ""
    # Items that fit the filters but miss some of the words, each with the
    # words it lacks, so the AI can judge whether those words matter.
    close: list[dict] = field(default_factory=list)
    # Items that match but cannot be bought now, so the AI says "sold out"
    # instead of "we don't have that".
    sold_out: list[dict] = field(default_factory=list)


MAX_CLOSE = 3
_TOKEN = re.compile(r"\w+")


def _missing_words(o: SalesOffering, words: list[str]) -> list[str]:
    # The same prefix rule the database search uses ("silk" matches "silks").
    tokens = set(_TOKEN.findall(offering_search_text(o).casefold()))
    return [w for w in words if not any(t.startswith(w) for t in tokens)]


def _attr_matches(attrs: dict, wanted: dict) -> bool:
    for key, value in (wanted or {}).items():
        have = (attrs or {}).get(key)
        if have is None:
            return False
        if isinstance(have, (int, float)) and not isinstance(have, bool):
            try:
                if float(have) != float(value):
                    return False
            except (TypeError, ValueError):
                return False
        elif str(value).casefold() not in str(have).casefold():
            return False
    return True


def _can_buy(o: SalesOffering) -> bool:
    return bool(o.is_available) and (o.stock_qty is None or o.stock_qty > 0)


async def search_offerings(
    db,
    agent_id,
    *,
    keywords: str | None = None,
    kind: str | None = None,
    category: str | None = None,
    min_price=None,
    max_price=None,
    attributes: dict | None = None,
    include_unavailable: bool = False,
    now: datetime,
    limit: int = MAX_RESULTS,
    campaign=None,
) -> SearchResult:
    every = select(SalesOffering).where(SalesOffering.agent_id == agent_id,
                                        SalesOffering.is_active.is_(True))
    if kind:
        every = every.where(func.lower(SalesOffering.kind) == kind.casefold())
    if category:
        every = every.where(SalesOffering.category.ilike(f"%{category}%"))
    base = every
    if not include_unavailable:
        base = base.where(SalesOffering.is_available.is_(True),
                          (SalesOffering.stock_qty.is_(None)) | (SalesOffering.stock_qty > 0))

    # The problem: "silk saree under 5000" must not offer a cotton saree just
    # because it shares the word "saree". So items matching EVERY word come
    # first and, if there are any, they are the answer. Only when none
    # match every word does the search widen to items matching SOME of the
    # words, and the result says so, so the assistant can say "not exactly,
    # but...". Filters (budget, attributes, stock) apply at every step.
    #
    # Two more problems, found in a real test chat:
    # - "silk saree for my sister's wedding" matched only the saree whose
    #   description says "wedding", and the AI told the customer it was the
    #   only one under her budget. So items that fit every filter but miss a
    #   word come back too, apart from the answer, with the missing words.
    # - A sold-out saree was hidden, so the AI said it was "not listed". So
    #   items that match but cannot be bought come back, marked sold out.
    offers = await live_offers(db, agent_id, campaign)
    lo = _dec(min_price)
    hi = _dec(max_price)
    cap = max(1, min(limit, MAX_RESULTS))

    def fits(o) -> Quote | None:
        if attributes and not _attr_matches(o.attributes, attributes):
            return None
        q = quote_for(o, offers, now)
        if lo is not None or hi is not None:
            if q.final is None:
                return None  # no saved price: cannot be said to fit a budget
            if lo is not None and q.final < lo:
                return None
            if hi is not None and q.final > hi:
                return None
        return q

    def keep(rows, n: int = cap, skip: set | None = None) -> tuple[list[dict], list]:
        items, kept = [], []
        for o in rows:
            if skip and o.id in skip:
                continue
            q = fits(o)
            if q is None:
                continue
            items.append(offering_fact(o, q))
            kept.append(o)
            if len(items) >= n:
                break
        return items, kept

    async def sold_out(match) -> list[dict]:
        # Whatever its price: she asked for it by name, and "sold out" is the
        # truth even when it is above her budget. "Not sold here" is not.
        if include_unavailable:
            return []
        rows = (await db.execute(every.where(match).limit(200))).scalars().all()
        out = []
        for o in rows:
            if _can_buy(o) or (attributes and not _attr_matches(o.attributes, attributes)):
                continue
            out.append(offering_fact(o, quote_for(o, offers, now)))
            if len(out) >= MAX_CLOSE:
                break
        return out

    words = _keywords(keywords)
    if not words:
        items, _ = keep((await db.execute(base.order_by(SalesOffering.name).limit(200))).scalars().all())
        return SearchResult(items, "" if items else NOTHING_MATCHES)

    match_all, rank = _fts_and(SalesOffering.search, words)
    items, kept = keep((await db.execute(base.where(match_all).order_by(rank.desc()).limit(200))).scalars().all())
    match_any, rank_any = _fts_or(SalesOffering.search, words)
    if items:
        close: list[dict] = []
        if len(words) > 1:
            rows = (await db.execute(base.where(match_any).order_by(rank_any.desc()).limit(200))).scalars().all()
            facts, objs = keep(rows, MAX_CLOSE, skip={o.id for o in kept})
            for fact, o in zip(facts, objs):
                close.append({**fact, "missing_words": _missing_words(o, words)})
        return SearchResult(items, CLOSE_MATCHES if close else "", close=close)

    gone = await sold_out(match_all)
    rows = (await db.execute(base.where(match_any).order_by(rank_any.desc()).limit(200))).scalars().all()
    if not rows:
        likes = [SalesOffering.search_text.ilike(f"%{w}%") for w in words]
        rows = (await db.execute(base.where(or_(*likes)).limit(200))).scalars().all()
    items, _ = keep(rows)
    if items:
        return SearchResult(items, PARTIAL_MATCH + (" " + SOLD_OUT if gone else ""), sold_out=gone)
    if gone:
        return SearchResult([], SOLD_OUT, sold_out=gone)
    return SearchResult([], NOTHING_MATCHES)


NOTHING_MATCHES = "Nothing in this business's saved catalogue matches. Do not suggest items that are not listed."
PARTIAL_MATCH = ("Nothing matches every word the customer used. These match only some of them: say so "
                 "plainly before suggesting them.")
CLOSE_MATCHES = ("'results' match every word. 'close_matches' fit the same budget and filters but lack "
                 "the words in 'missing_words'. If a missing word is not essential to what the customer "
                 "wants (an occasion, who it is for), offer them too and say how they differ. Never say "
                 "the results are the only ones, or count them, while close matches exist.")
SOLD_OUT = ("The items in 'sold_out' are in the catalogue but cannot be bought right now. Say they are "
            "sold out or unavailable at the moment, never that they are not listed or not sold here.")


def _dec(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


async def get_offering(db, agent_id, offering_id) -> SalesOffering | None:
    try:
        oid = uuid.UUID(str(offering_id))
    except ValueError:
        return None
    return (
        await db.execute(
            select(SalesOffering).where(SalesOffering.id == oid, SalesOffering.agent_id == agent_id,
                                        SalesOffering.is_active.is_(True))
        )
    ).scalar_one_or_none()


ALL_ANSWERS_LIMIT = 15


async def search_knowledge(db, agent_id, query: str, *, limit: int = 4) -> tuple[list[dict], bool]:
    """
    The business's saved answers for a question, and whether the words matched.

    The problem: customers ask "shop timings?" while the owner wrote "Store
    hours". Word search cannot see that those mean the same thing. So when
    no answer shares a word with the question and the business has only a
    handful of answers, all of them are returned, marked as not matched, and
    the assistant decides whether one really answers the question. A large
    knowledge base is never dumped this way.
    """
    base = select(SalesKnowledge).where(SalesKnowledge.agent_id == agent_id,
                                        SalesKnowledge.is_active.is_(True))

    def view(rows):
        return [{"id": str(k.id), "kind": k.kind, "title": k.title, "answer": k.body[:2000]} for k in rows]

    words = _keywords(query)
    if words:
        for builder in (_fts_and, _fts_or):
            match, rank = builder(SalesKnowledge.search, words)
            rows = (await db.execute(base.where(match).order_by(rank.desc()).limit(limit))).scalars().all()
            if rows:
                return view(rows), True
        likes = [SalesKnowledge.search_text.ilike(f"%{w}%") for w in words]
        rows = (await db.execute(base.where(or_(*likes)).limit(limit))).scalars().all()
        if rows:
            return view(rows), True
    rows = (await db.execute(base.order_by(SalesKnowledge.title).limit(ALL_ANSWERS_LIMIT + 1))).scalars().all()
    if len(rows) > ALL_ANSWERS_LIMIT:
        return [], False
    return view(rows), False


# ---------------------------------------------------------------- CSV import


@dataclass
class ImportReport:
    created: int = 0
    updated: int = 0
    errors: list[dict] = field(default_factory=list)
    unknown_columns: list[str] = field(default_factory=list)
    saved: bool = False


def _parse_bool(v: str) -> bool | None:
    t = (v or "").strip().casefold()
    if t in ("", ):
        return None
    if t in ("1", "yes", "y", "true", "available", "in stock"):
        return True
    if t in ("0", "no", "n", "false", "unavailable", "out of stock"):
        return False
    raise ValueError(f"'{v}' is not yes or no")


def _attr_value(raw: str, kind: str):
    raw = raw.strip()
    if kind in ("number", "money"):
        try:
            d = Decimal(raw.replace(",", ""))
        except InvalidOperation:
            raise ValueError(f"'{raw}' is not a number") from None
        return int(d) if d == d.to_integral_value() else float(d)
    if kind == "boolean":
        return _parse_bool(raw)
    if kind == "multi_choice":
        return [p.strip() for p in raw.split("|") if p.strip()]
    return raw


async def import_offerings_csv(db, agent_id, cfg: SalesConfig, data: bytes, *, dry_run: bool) -> ImportReport:
    """
    Add or update offerings from a spreadsheet saved as CSV.

    Columns: code, name, kind, category, description, price, currency,
    price_unit, stock_qty, is_available, link — and one column per attribute
    the business defined in its settings (e.g. "colour", "location"). A row
    with a code updates the item with that code; a row without one adds a new
    item. All or nothing: if any row has a problem, nothing is saved, and
    every problem is listed with its row number.
    """
    report = ImportReport()
    if len(data) > CSV_MAX_BYTES:
        report.errors.append({"row": 0, "message": "The file is larger than 2 MB."})
        return report
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        report.errors.append({"row": 0, "message": "Save the file as CSV UTF-8 and try again."})
        return report
    reader = csv.DictReader(io.StringIO(text))
    headers = [h.strip().casefold() for h in (reader.fieldnames or [])]
    if "name" not in headers:
        report.errors.append({"row": 1, "message": "The first row must name the columns, including 'name'."})
        return report
    attr_defs = {a.key: a for a in cfg.offering_attributes}
    report.unknown_columns = [h for h in headers if h not in CORE_COLUMNS and h not in attr_defs]

    existing = {
        o.code: o
        for o in (await db.execute(select(SalesOffering).where(SalesOffering.agent_id == agent_id))).scalars()
        if o.code
    }
    default_kind = cfg.offering_kinds[0]
    pending: list[tuple[SalesOffering | None, dict]] = []
    seen_codes: set[str] = set()
    for i, raw in enumerate(reader, start=2):
        if i - 1 > CSV_MAX_ROWS:
            report.errors.append({"row": i, "message": f"More than {CSV_MAX_ROWS} rows. Split the file."})
            break
        row = {(k or "").strip().casefold(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        try:
            name = row.get("name", "")
            if not name:
                raise ValueError("'name' is empty")
            code = row.get("code") or None
            if code:
                if code in seen_codes:
                    raise ValueError(f"code '{code}' appears twice in the file")
                seen_codes.add(code)
            values = {
                "name": name[:200],
                "kind": (row.get("kind") or default_kind)[:40],
                "category": row.get("category", "")[:120],
                "description": row.get("description", ""),
                "price_unit": row.get("price_unit", "")[:40],
                "link": row.get("link", "")[:500],
                "currency": (row.get("currency") or "INR").upper()[:3],
                "code": code,
            }
            price_raw = row.get("price", "").replace(",", "").replace("₹", "")
            if price_raw:
                price = Decimal(price_raw)
                if price < 0:
                    raise ValueError("price cannot be negative")
                values["price"] = price
            else:
                values["price"] = None
            stock_raw = row.get("stock_qty", "")
            values["stock_qty"] = int(stock_raw) if stock_raw else None
            avail = _parse_bool(row.get("is_available", ""))
            values["is_available"] = True if avail is None else avail
            attrs = {}
            for key, d in attr_defs.items():
                if row.get(key):
                    val = _attr_value(row[key], d.type)
                    if d.type == "choice" and d.options and val not in d.options:
                        raise ValueError(f"'{d.label}' must be one of {', '.join(d.options)}")
                    attrs[key] = val
            values["attributes"] = attrs
        except (ValueError, InvalidOperation) as exc:
            report.errors.append({"row": i, "message": str(exc) or "could not read this row"})
            continue
        pending.append((existing.get(code) if code else None, values))

    if report.errors or dry_run:
        report.created = sum(1 for o, _ in pending if o is None)
        report.updated = sum(1 for o, _ in pending if o is not None)
        return report

    for current, values in pending:
        if current is None:
            current = SalesOffering(id=uuid.uuid4(), agent_id=agent_id, is_active=True)
            db.add(current)
            report.created += 1
        else:
            report.updated += 1
        for k, v in values.items():
            setattr(current, k, v)
        current.search_text = offering_search_text(current)
    report.saved = True
    return report
