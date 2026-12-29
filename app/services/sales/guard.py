"""
Sales Assistant — no made-up prices leave the building.

The problem: instructions are not guarantees
--------------------------------------------
The prompt tells the AI "never state a price a tool did not give you". Most
of the time it obeys. Sometimes it writes "₹3,500" because it sounds right.
To a customer that is the shop's written word.

So before an AI reply is queued, every amount of money and every percentage
in it is checked against the numbers that came from the database IN THIS
TURN (tool results), plus numbers the customer wrote themselves ("under
5000") and numbers in the owner's own settings. An amount found nowhere there
fails the check. The processor then asks the AI once more, with a warning,
and if it fails again the reply is not sent: the owner is asked instead.

Indian amounts are understood as written: "₹4,800", "Rs. 4800", "4800
rupees", "80 lakh", "1.2 crore", "45k".

Prices from an EARLIER turn do not count. A price said yesterday may have
changed since, so the AI has to look it up again before repeating it.

A real number can still be the wrong number
-------------------------------------------
"The green saree is ₹4,080" passes a plain number check if ₹4,080 is the
MAROON saree's price, looked up in the same turn. So when a sentence names
an item, its amounts must be that item's own figures. The same idea covers
the other ways a reply can sound sure and be wrong:

  - an item the lookup said is sold out, described as available;
  - a stock count ("only 2 left") or a time promise ("in 3 days") that no
    lookup and no customer message contains;
  - an offer mentioned by name that no lookup returned this turn, which is
    how an EXPIRED offer shows up (live offers are the only ones looked up);
  - a policy claim (delivery, returns, warranty, instalments, setup) when no
    lookup this turn said anything on that topic, unless the reply is only
    saying the team will check.

A booking, order or payment the assistant cannot know about
------------------------------------------------------------
"Your booking is confirmed" or "we have received your payment" would be a
promise from the business. The assistant has no lookup that could know
either: bookings and payments are confirmed by a person (or, later, a
connected system). So such a sentence is always refused, unless it is only
saying what will happen ("once payment is received, we will confirm").
"See you on Saturday" is the same promise in friendlier words. It is refused
unless a person has confirmed a date for this customer.

What this does NOT do: it cannot prove a sentence true. It reads words and
numbers, mostly in English and Tanglish; a claim written in Tamil script
with no number in it can pass. It lowers the chance of a confident wrong
answer; it does not remove it. The prompt's rules and the owner's review of
flagged chats are still needed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

_NUM = r"(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_MONEY_RE = re.compile(
    r"(?:(?P<cur>₹|rs\.?|inr|\$|usd|aed)\s*" + _NUM.replace("(", "(?P<a>", 1) + r"(?:\s*(?P<ua>lakhs?|lacs?|crores?|cr|k)\b)?)"
    r"|(?:" + _NUM.replace("(", "(?P<b>", 1) + r"\s*(?P<ub>lakhs?|lacs?|crores?|cr|k)?\s*(?:rupees|rs\b|inr\b))"
    r"|(?:" + _NUM.replace("(", "(?P<c>", 1) + r"\s*(?P<uc>lakhs?|lacs?|crores?|cr)\b)",
    re.IGNORECASE,
)
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent\b|per cent\b)", re.IGNORECASE)
_ANY_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")

_MULT = {"lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000,
         "crore": 10_000_000, "crores": 10_000_000, "cr": 10_000_000, "k": 1000}


def _dec(text: str) -> Decimal | None:
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None


def money_mentions(text: str) -> list[Decimal]:
    out = []
    for m in _MONEY_RE.finditer(text or ""):
        num = m.group("a") or m.group("b") or m.group("c")
        unit = (m.group("ua") or m.group("ub") or m.group("uc") or "").casefold()
        value = _dec(num)
        if value is None:
            continue
        out.append(value * _MULT.get(unit, 1))
    return out


def percent_mentions(text: str) -> list[Decimal]:
    return [d for d in (_dec(x) for x in _PCT_RE.findall(text or "")) if d is not None]


def numbers_in(obj) -> set[Decimal]:
    """Every number anywhere in a tool result or a piece of text."""
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    found = set()
    for raw in _ANY_NUM_RE.findall(text):
        d = _dec(raw)
        if d is not None:
            found.add(d.normalize())
    # "80 lakh" in the source counts as 8,000,000 too.
    for m in money_mentions(text):
        found.add(m.normalize())
    return found


@dataclass
class GuardResult:
    ok: bool
    unsupported: list[str] = field(default_factory=list)

    @property
    def warning(self) -> str:
        return (
            "Your reply was not sent because of: " + "; ".join(self.unsupported) + ". Every price, "
            "discount, offer, stock level, time and policy must come from a tool in this turn, and a price "
            "must be the price of the item it is next to. Look it up with a tool, or leave it out and offer "
            "to check with the team (request_human_support). Never estimate."
        )


# ---------------------------------------------------------------- binding

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_NAME_SKIP = {"the", "and", "with", "for", "from", "pack", "set", "new", "one"}
_SEGMENT_RE = re.compile(r"(?<=[.!?;])\s+|\n+|\s+\|\s+")

_COUNT_RE = re.compile(
    r"(?:only\s+)?(\d+)\s*(?:pieces?|pcs|units?|nos|items?)?\s*(?:left|remaining|in stock)\b"
    r"|\bonly\s+(\d+)\s+(?:pieces?|pcs|units?|nos|items?|left)\b",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(
    r"(?<![\d,.])(\d+(?:\.\d+)?)(?:\s*(?:-|\bto\b)\s*\d+)?\s*(?:working\s+|business\s+)?"
    r"\b(?:days?|hours?|hrs?|weeks?|months?|mins?|minutes?|naal|natkal)\b",
    re.IGNORECASE,
)

_AVAILABLE_WORDS = ("in stock", "available", "ready stock", "irukku", "irukkudhu", "irukkuthu",
                    "kidaikkum", "இருக்கு", "உள்ளது", "கிடைக்கும்")
_NOT_AVAILABLE_WORDS = ("not ", "no ", "isn't", "aren't", "don't", "doesn't", "can't", "out of stock",
                        "sold out", "unavailable", "no longer", "illa", "illai", "illay", "இல்லை")
_SOLD_OUT_PHRASES = ("out of stock", "sold out", "unavailable", "not available", "stock illa")

# Policy topics: a reply may only state one as a fact if a lookup this turn
# spoke about it. Words, not industries: every kind of business has these.
POLICY_TOPICS = {
    "delivery": ("deliver", "shipping", "ship ", "ships ", "courier", "dispatch"),
    "returns": ("return", "refund", "exchange", "replace"),
    "warranty": ("warranty", "guarantee"),
    "instalments": ("emi", "instalment", "installment", "cash on delivery", "cod "),
    "installation or visit": ("install", "on-site", "home visit"),
}
_HEDGES = ("check", "confirm", "team", "ask", "let you know", "get back", "not sure", "don't have",
           "do not have", "cannot say", "can't say", "will reply", "paarthu", "solren", "kettu")
_WITH_TEAM = ("team", "confirm", "let you know", "get back", "will reply")


def _tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall((text or "").casefold()) if len(t) >= 3 and not t.isdigit()}


def _name_tokens(name: str) -> set[str]:
    return _tokens(name) - _NAME_SKIP


def _walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def offering_facts(tool_results: list) -> dict[str, dict]:
    """Every item a tool returned this turn: id -> {name, numbers, availability, offer}."""
    items: dict[str, dict] = {}
    for d in _walk(tool_results or []):
        if not (isinstance(d.get("id"), str) and isinstance(d.get("name"), str)
                and ("availability" in d or "final_price" in d or "price" in d)):
            continue
        item = items.setdefault(d["id"], {"name": d["name"], "numbers": set(), "availability": set(),
                                          "offers": set()})
        item["numbers"] |= numbers_in(d)
        if d.get("availability"):
            item["availability"].add(str(d["availability"]))
        if d.get("offer"):
            item["offers"].add(str(d["offer"]))
    return items


def mentions(text: str, name: str) -> bool:
    """Whether a reply is about this item: at least half the words of its name, and two or more."""
    nt = _name_tokens(name)
    hits = len(nt & _tokens(text))
    return bool(nt) and hits >= min(2, len(nt)) and hits * 2 >= len(nt)


def _named(segment: str, items: dict[str, dict]) -> list[dict]:
    """The items a sentence is about: the best match on the words of their names."""
    words = _tokens(segment)
    scored = []
    for item in items.values():
        nt = _name_tokens(item["name"])
        if not nt:
            continue
        score = len(nt & words)
        if score >= min(2, len(nt)):
            scored.append((score, item))
    if not scored:
        return []
    best = max(s for s, _ in scored)
    return [item for s, item in scored if s == best]


def _word_re(word: str) -> re.Pattern:
    # A word must start where a word starts ("ship" is not inside "membership").
    # A trailing space in the list means the whole word ("cod " is not "code").
    tail = r"(?![^\W_])" if word.endswith(" ") else ""
    return re.compile(r"(?<![^\W_])" + re.escape(word.strip()) + tail, re.IGNORECASE)


_WORD_CACHE: dict[str, re.Pattern] = {}


def _has(text: str, words) -> bool:
    for w in words:
        pat = _WORD_CACHE.get(w)
        if pat is None:
            pat = _WORD_CACHE[w] = _word_re(w)
        if pat.search(text or ""):
            return True
    return False


_COMMIT_NOUNS = (r"(?:booking|order|appointment|reservation|admission|enrol?ment|registration|membership|"
                 r"slot|seat|site visit|visit|demo|consultation|payment|advance|deposit|amount|purchase)")
_COMMITMENT_RES = (
    re.compile(r"\b" + _COMMIT_NOUNS + r"\b[^.!?\n]{0,40}?\b(?:is|has been|have been|was|are|got)\s+(?:now\s+|all\s+)?"
               r"(?:confirmed|booked|reserved|received|done|completed|successful|processed|approved|placed)\b",
               re.IGNORECASE),
    re.compile(r"\b(?:i|we)(?:'ve| have)?\s+(?:now\s+)?(?:confirmed|booked|reserved|blocked|scheduled)\b", re.IGNORECASE),
    re.compile(r"\b(?:i|we)(?:'ve| have)?\s+(?:now\s+)?(?:received|got)\s+(?:your\s+|the\s+)?"
               r"(?:payment|amount|money|transfer|advance|deposit)\b", re.IGNORECASE),
    re.compile(r"\byou(?:'re| are)\s+(?:now\s+|all\s+)?(?:enrolled|admitted|booked|registered|confirmed)\b", re.IGNORECASE),
)
# "See you on Saturday" treats a date the customer asked for as agreed.
_DAY = (r"(?:mon|tues|wednes|thurs|fri|satur|sun)day|tomorrow|today|tonight|then|there|"
        r"\d{1,2}(?:st|nd|rd|th)?(?:\s*[:.]\d{2})?\s*(?:am|pm|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)?")
_SEE_YOU_RE = re.compile(r"\b(?:see|meet|expect|expecting)\s+you\s+(?:all\s+)?(?:on\s+|at\s+|this\s+|next\s+|here\s+)*"
                         r"(?:the\s+)?(?:" + _DAY + r")\b", re.IGNORECASE)
# Saying what WILL happen is not a claim that it has.
_CONDITIONAL = ("once ", "after ", "when ", "if ", "until ", "will be", "can be", "would be", "to confirm",
                "before ", "as soon as")


def commitment_claims(reply: str, *, date_confirmed: bool = False) -> list[str]:
    """
    Sentences that say a booking, order or payment is already confirmed.
    `date_confirmed`: a person has confirmed a date for this customer, so
    "see you on Saturday" may be true and is let through.
    """
    out = []
    for seg in (s for s in _SEGMENT_RE.split(reply or "") if s and s.strip()):
        low = seg.casefold()
        if any(w in low for w in _CONDITIONAL):
            continue
        for rx in _COMMITMENT_RES:
            m = rx.search(seg)
            if m:
                out.append(f"'{m.group(0).strip()}', which only the business can confirm")
                break
        else:
            m = None if date_confirmed else _SEE_YOU_RE.search(seg)
            if m:
                out.append(f"'{m.group(0).strip()}', but nobody has confirmed that date")
    return out


def check_reply(reply: str, *, allowed_sources: list, tool_results: list | None = None,
                customer_texts: list[str] | None = None, escalated: bool = False,
                known_offer_names: list[str] | None = None, date_confirmed: bool = False) -> GuardResult:
    allowed: set[Decimal] = set()
    for source in allowed_sources:
        allowed |= numbers_in(source)
    bad: list[str] = []
    for amount in money_mentions(reply):
        if amount.normalize() not in allowed:
            bad.append(f"the amount {amount.normalize():f}")
    for pct in percent_mentions(reply):
        if pct.normalize() not in allowed:
            bad.append(f"{pct.normalize():f}%")

    # Counts and time promises: the number must have come from somewhere.
    for m in _COUNT_RE.finditer(reply or ""):
        n = _dec(m.group(1) or m.group(2))
        if n is not None and n.normalize() not in allowed:
            bad.append(f"a stock count of {n.normalize():f}")
    for m in _DURATION_RE.finditer(reply or ""):
        n = _dec(m.group(1))
        if n is not None and n.normalize() not in allowed:
            bad.append(f"the time '{m.group(0).strip()}'")

    bad.extend(commitment_claims(reply, date_confirmed=date_confirmed))

    if tool_results is None:
        return GuardResult(not bad, bad)

    items = offering_facts(tool_results)
    # Numbers that are nobody's price: what the customer wrote ("under 5000")
    # and the business's own settings. They may sit next to any item.
    results_ids = {id(r) for r in tool_results}
    outside: set[Decimal] = set()
    for source in [*allowed_sources, *(customer_texts or [])]:
        if id(source) not in results_ids:
            outside |= numbers_in(source)
    any_item_numbers = set().union(*(i["numbers"] for i in items.values())) if items else set()

    for segment in (s for s in _SEGMENT_RE.split(reply or "") if s and s.strip()):
        named = _named(segment, items)
        if not named:
            continue
        own = set().union(*(i["numbers"] for i in named)) | outside
        label = " / ".join(i["name"] for i in named)
        for amount in money_mentions(segment):
            a = amount.normalize()
            if a in any_item_numbers and a not in own:
                bad.append(f"the amount {a:f} next to '{label}', which is not that item's price")
        for pct in percent_mentions(segment):
            p = pct.normalize()
            if p in any_item_numbers and p not in own:
                bad.append(f"{p:f}% next to '{label}', which is not that item's discount")
        states = set().union(*(i["availability"] for i in named))
        if len(named) == 1 and states:
            sold_out = all(s in ("out of stock", "not available") for s in states)
            if sold_out and _has(segment, _AVAILABLE_WORDS) and not _has(segment, _NOT_AVAILABLE_WORDS):
                bad.append(f"'{label}' described as available, but the lookup says {sorted(states)[0]}")
            if not sold_out and _has(segment, _SOLD_OUT_PHRASES):
                bad.append(f"'{label}' described as sold out, but the lookup says it is available")

    # Offers by name: only ones a lookup returned this turn (that is, live).
    live = set()
    for d in _walk(tool_results or []):
        if isinstance(d.get("offer"), str):
            live.add(d["offer"].casefold())
    low = (reply or "").casefold()
    for name in known_offer_names or []:
        n = (name or "").strip().casefold()
        if len(n) >= 4 and n not in live and re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", low):
            bad.append(f"the offer '{name}', which is not running now")

    # Policy topics: stated as fact only if a lookup spoke about them.
    looked_up = json.dumps(tool_results or [], ensure_ascii=False, default=str).casefold()
    for topic, words in POLICY_TOPICS.items():
        said = [s for s in _SEGMENT_RE.split(reply or "") if s and _has(s, words)]
        if not said or _has(looked_up, words):
            continue
        # "I'll check delivery to Madurai with the team" is not a claim.
        if all(_has(s, _HEDGES) for s in said) and (escalated or all(_has(s, _WITH_TEAM) for s in said)):
            continue
        bad.append(f"a {topic} claim that no lookup this turn supports")
    return GuardResult(not bad, list(dict.fromkeys(bad)))
