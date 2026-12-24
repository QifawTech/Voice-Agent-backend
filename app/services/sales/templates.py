"""
Sales Assistant, phase 5: Meta-approved templates, filled per customer.

The problem: Priya asked about a silk saree on Monday and has not written
since. On Wednesday the shop wants to follow up. WhatsApp no longer allows a
normal message, because more than 24 hours have passed since Priya last
wrote. Only a template Meta approved in advance may be sent, and its blanks
({{1}}, {{2}}) must be filled with real values: her name, the saree, the
shop's name.

This module:

  - reads what Meta approved for this business's own WhatsApp account (the
    rows services/whatsapp_approvals.py copied from Meta);
  - keeps the business's choice of what goes into each blank (sales_templates);
  - fills the blanks for one customer, and says plainly which are missing;
  - builds the exact message Meta expects;
  - refuses a template that is not approved, or that this business has
    switched off, or that uses a part we cannot fill yet.

Nothing here can make a template "approved". Only Meta's answer can, and the
status shown is always the one from the last sync or status webhook.

A saved message (sales_saved_messages) is different: it is the business's
own text, sent only while the 24-hour window is open, and Meta never sees it
in advance. The two are kept apart in the database and on screen.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote

from sqlalchemy import select

from app.models.sales import SalesCampaign, SalesContact, SalesLead
from app.models.sales_automation import SalesTemplate
from app.models.whatsapp_template_status import SYNC_MARKER, WhatsAppTemplateStatus
from app.services.channel_settings import _agent_row
from app.services.sales.config import SalesConfig
from app.services.whatsapp_templates import clean_value

# Meta's limits (developers.facebook.com, template components, read 18 Dec 2026).
HEADER_TEXT_MAX = 60
BODY_MAX = 1024
URL_PARAM_MAX = 2000
COUPON_MAX = 15
PARAM_MAX = 1024

SENDABLE = "APPROVED"
_VAR = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
_MEDIA_HEADERS = {"IMAGE": "image", "VIDEO": "video", "DOCUMENT": "document"}
_SUPPORTED_BUTTONS = {"QUICK_REPLY", "URL", "PHONE_NUMBER", "COPY_CODE"}

# Where a blank's value can come from. Industry-free on purpose: a lead's own
# details are named by the business ("lead.visit_date", "lead.course").
FIXED_SOURCES = {
    "customer.name": "Customer's WhatsApp name",
    "customer.phone": "Customer's WhatsApp number",
    "lead.stage": "Lead stage",
    "lead.title": "Lead title",
    "campaign.name": "Campaign name",
    "campaign.ends_on": "Campaign end date",
    "business.name": "Business name",
    "business.address": "Business address",
    "business.website": "Business website",
    "business.opening_hours": "Opening hours",
}


class TemplateError(ValueError):
    """A template cannot be used. The message is one plain sentence."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- reading Meta's template


@dataclass
class Slot:
    """One blank in a template: where it is and what it needs."""

    key: str  # "header.1", "body.2", "body.first_name", "button.1", "header.media"
    part: str  # header | body | button
    name: str  # "1" or "first_name"; for media, the media kind
    kind: str  # text | image | video | document | url | coupon
    example: str = ""
    button_index: int | None = None


@dataclass
class Parsed:
    """Meta's template, in the shape the Sales Assistant fills."""

    header_format: str | None = None  # TEXT | IMAGE | VIDEO | DOCUMENT | LOCATION
    header_text: str = ""
    body: str = ""
    footer: str = ""
    buttons: list[dict] = field(default_factory=list)  # {index, type, text, url?, phone?}
    slots: list[Slot] = field(default_factory=list)
    named: bool = False
    unsupported: list[str] = field(default_factory=list)


def parse(row: WhatsAppTemplateStatus) -> Parsed:
    """Meta's components, reduced to blanks and wording. Never raises."""
    out = Parsed(named=(row.parameter_format or "positional") == "named")
    components = row.components or []
    if not components:
        # Synced before components were kept: the body and quick replies are
        # all we know. Good enough for a body-only template.
        out.body = row.body or ""
        out.buttons = [{"index": i, "type": "QUICK_REPLY", "text": t} for i, t in enumerate(row.buttons or [])]
    for c in components:
        kind = (c.get("type") or "").upper()
        if kind == "HEADER":
            fmt = (c.get("format") or "TEXT").upper()
            out.header_format = fmt
            if fmt == "TEXT":
                out.header_text = c.get("text") or ""
            elif fmt in _MEDIA_HEADERS:
                media = _MEDIA_HEADERS[fmt]
                out.slots.append(Slot("header.media", "header", media, media))
            else:
                out.unsupported.append(f"a {fmt.lower()} header")
        elif kind == "BODY":
            out.body = c.get("text") or ""
        elif kind == "FOOTER":
            out.footer = c.get("text") or ""
        elif kind == "BUTTONS":
            for i, b in enumerate(c.get("buttons") or []):
                btype = (b.get("type") or "").upper()
                entry = {"index": i, "type": btype, "text": b.get("text") or ""}
                if btype == "URL":
                    entry["url"] = b.get("url") or ""
                    if _VAR.search(entry["url"]):
                        ex = (b.get("example") or [""])[0] if isinstance(b.get("example"), list) else ""
                        out.slots.append(Slot(f"button.{i}", "button", "1", "url", ex, i))
                elif btype == "PHONE_NUMBER":
                    entry["phone"] = b.get("phone_number") or ""
                elif btype == "COPY_CODE":
                    ex = b.get("example") or ""
                    out.slots.append(Slot(f"button.{i}", "button", "1", "coupon",
                                          ex[0] if isinstance(ex, list) and ex else str(ex), i))
                elif btype not in _SUPPORTED_BUTTONS:
                    out.unsupported.append(f"a {btype.lower().replace('_', ' ')} button")
                out.buttons.append(entry)
    examples = _examples(components)
    appearance: dict[str, int] = {}
    for part, text in (("header", out.header_text if out.header_format in (None, "TEXT") else ""),
                       ("body", out.body)):
        for name in _VAR.findall(text or ""):
            key = f"{part}.{name}"
            if key in appearance:
                continue
            appearance[key] = len(appearance)
            out.slots.append(Slot(key, part, name, "text", examples.get((part, name), "")))
    # A readable order: header, body, buttons. Positional blanks by number
    # ({{1}}, {{2}}), named ones in the order they appear in the text: that
    # is also the order Meta expects their values in.
    order = {"header": 0, "body": 1, "button": 2}
    out.slots.sort(key=lambda s: (order[s.part], s.button_index or 0,
                                  int(s.name) if s.name.isdigit() else 10**6 + appearance.get(s.key, 0)))
    return out


def _examples(components: list) -> dict:
    found: dict = {}
    for c in components:
        kind = (c.get("type") or "").lower()
        ex = c.get("example") or {}
        if kind == "header":
            vals = ex.get("header_text") or []
            for i, v in enumerate(vals, start=1):
                found[("header", str(i))] = str(v)
            for item in ex.get("header_text_named_params") or []:
                found[("header", item.get("param_name", ""))] = str(item.get("example", ""))
        elif kind == "body":
            rows = ex.get("body_text") or []
            if rows and isinstance(rows[0], list):
                for i, v in enumerate(rows[0], start=1):
                    found[("body", str(i))] = str(v)
            for item in ex.get("body_text_named_params") or []:
                found[("body", item.get("param_name", ""))] = str(item.get("example", ""))
    return found


# ---------------------------------------------------------------- which account, which templates


def account_of(agent) -> str | None:
    """This business's own WhatsApp Business Account id. Never the platform's."""
    row = _agent_row(agent, "whatsapp")
    if row is None:
        return None
    return (row.config or {}).get("business_account_id") or None


@dataclass
class Catalog:
    account: str | None
    synced_at: datetime | None
    rows: list[WhatsAppTemplateStatus]
    mappings: dict[tuple[str, str], SalesTemplate]


async def catalog(db, agent) -> Catalog:
    """Every template Meta has on this business's account, with this business's mapping."""
    waba = account_of(agent)
    rows: list[WhatsAppTemplateStatus] = []
    synced_at = None
    if waba:
        all_rows = (await db.execute(select(WhatsAppTemplateStatus).where(
            WhatsAppTemplateStatus.business_account_id == waba))).scalars().all()
        marker = next((r for r in all_rows if r.name == SYNC_MARKER), None)
        synced_at = marker.synced_at if marker else None
        rows = sorted((r for r in all_rows if r.name != SYNC_MARKER), key=lambda r: (r.name, r.language))
    maps = (await db.execute(select(SalesTemplate).where(SalesTemplate.agent_id == agent.id))).scalars().all()
    return Catalog(waba, synced_at, rows, {(m.name, m.language): m for m in maps})


async def meta_row(db, agent, name: str, language: str) -> WhatsAppTemplateStatus | None:
    waba = account_of(agent)
    if not waba:
        return None
    return (await db.execute(select(WhatsAppTemplateStatus).where(
        WhatsAppTemplateStatus.business_account_id == waba, WhatsAppTemplateStatus.name == name,
        WhatsAppTemplateStatus.language == language))).scalar_one_or_none()


async def get_mapping(db, agent_id, template_id) -> SalesTemplate | None:
    try:
        tid = uuid.UUID(str(template_id))
    except (ValueError, TypeError):
        return None
    return (await db.execute(select(SalesTemplate).where(SalesTemplate.id == tid,
                                                         SalesTemplate.agent_id == agent_id))).scalar_one_or_none()


def problems(row: WhatsAppTemplateStatus | None, mapping: SalesTemplate | None) -> list[tuple[str, str]]:
    """Why this template cannot be sent now, as (code, sentence). Empty: it can."""
    if row is None:
        return [("not_on_account", "Meta no longer lists this template on the business's WhatsApp account. "
                                   "Sync templates, or choose another.")]
    out = []
    if row.status != SENDABLE:
        reason = f" Meta's reason: {row.rejected_reason}." if row.rejected_reason else ""
        out.append(("not_approved", f"Meta's status for this template is {row.status}, not APPROVED, so it "
                                    f"cannot be sent.{reason}"))
    if (row.category or "").upper() == "AUTHENTICATION":
        out.append(("authentication", "This is a one-time-passcode template. The Sales Assistant never sends those."))
    parsed = parse(row)
    if parsed.unsupported:
        out.append(("unsupported", "This template uses " + ", ".join(parsed.unsupported) +
                    ", which the Sales Assistant cannot fill yet."))
    if mapping is not None and not mapping.enabled:
        out.append(("disabled", "This business has switched this template off."))
    return out


def is_marketing(row: WhatsAppTemplateStatus | None) -> bool:
    return (getattr(row, "category", "") or "").upper() == "MARKETING"


# ---------------------------------------------------------------- the business's mapping


def validate_mapping(parsed: Parsed, variables: dict, button_actions: dict, cfg: SalesConfig,
                     *, campaign_ids: set[str], media_ids: set[str]) -> dict:
    """
    Check what the owner chose for each blank. Returns the cleaned mapping.
    Raises TemplateError with one sentence for the first problem.
    """
    keys = {s.key: s for s in parsed.slots}
    clean: dict = {}
    field_keys = {f.key for f in cfg.lead_fields}
    for key, spec in (variables or {}).items():
        if key not in keys:
            raise TemplateError("unknown_slot", f"This template has no blank called {key}.")
        if not isinstance(spec, dict):
            raise TemplateError("bad_slot", f"The value for {key} is not set correctly.")
        slot = keys[key]
        source = str(spec.get("source") or "")
        fallback = clean_value(spec.get("fallback") or "", 200)
        if slot.part == "header" and slot.kind != "text":
            if source != "media" or str(spec.get("media_id") or "") not in media_ids:
                raise TemplateError("media", "Choose one of this business's files for the template's "
                                             f"{slot.kind} header.")
            clean[key] = {"source": "media", "media_id": str(spec["media_id"])}
            continue
        if source == "fixed":
            value = clean_value(spec.get("value") or "", PARAM_MAX)
            if not value:
                raise TemplateError("empty_fixed", f"Write the fixed text for {key}.")
            clean[key] = {"source": "fixed", "value": value}
            continue
        if source in FIXED_SOURCES:
            pass
        elif source.startswith("lead.") and source[5:] in field_keys:
            pass
        else:
            raise TemplateError("bad_source", f"Choose where the value for {key} comes from.")
        clean[key] = {"source": source, "fallback": fallback}
    actions: dict = {}
    quick = {str(b["index"]): b for b in parsed.buttons if b["type"] == "QUICK_REPLY"}
    allowed = {"ask_ai", "send_saved_message", "request_human", "opt_out", "stop_promotions", "opt_in_marketing"}
    for idx, action in (button_actions or {}).items():
        if str(idx) not in quick:
            raise TemplateError("unknown_button", f"Button {idx} is not a quick-reply button of this template.")
        a = dict(action or {})
        if a.get("type") not in allowed:
            raise TemplateError("bad_action", f"Choose what the “{quick[str(idx)]['text']}” button does.")
        if reads_as_leaving(quick[str(idx)]["text"]) and a["type"] not in LEAVING_ACTIONS:
            raise TemplateError("bad_action", f"The “{quick[str(idx)]['text']}” button must stop promotions or stop "
                                              "all messages: that is what it tells the customer.")
        actions[str(idx)] = {k: v for k, v in a.items() if k in ("type", "saved_message_id", "instructions", "text")}
    for idx, b in quick.items():
        actions.setdefault(idx, default_action(b["text"]))
    return {"variables": clean, "button_actions": actions}


def missing_slots(parsed: Parsed, variables: dict) -> list[str]:
    """Blanks with nothing chosen for them."""
    return [s.key for s in parsed.slots if s.key not in (variables or {})]


# ---------------------------------------------------------------- filling the blanks for one customer


@dataclass
class Context:
    """Everything a blank can be filled from, for one customer."""

    cfg: SalesConfig
    contact: SalesContact | None = None
    lead: SalesLead | None = None
    campaign: SalesCampaign | None = None
    # Normally a date nobody has confirmed is written "2026-12-21 (requested,
    # not yet confirmed)". Off only for "you asked us to call on ...".
    mark_requested_dates: bool = True


REQUESTED = " (requested, not yet confirmed)"


def _stage_label(cfg: SalesConfig, stage: str | None) -> str:
    s = cfg.stage(stage) if stage else None
    return s.label if s else (stage or "")


def source_value(source: str, ctx: Context) -> str:
    cfg, c, lead, camp = ctx.cfg, ctx.contact, ctx.lead, ctx.campaign
    if source == "customer.name":
        return (c.profile_name or "") if c else ""
    if source == "customer.phone":
        return (c.wa_id or "") if c and not c.wa_id.startswith("sim-") else ""
    if source == "lead.stage":
        return _stage_label(cfg, lead.stage) if lead else ""
    if source == "lead.title":
        return (lead.title or "") if lead else ""
    if source.startswith("lead."):
        if lead is None:
            return ""
        entry = (lead.fields or {}).get(source[5:]) or {}
        v = entry.get("value")
        if v is None or v == "" or v == []:
            return ""
        if isinstance(v, bool):
            return "yes" if v else "no"
        if isinstance(v, list):
            return ", ".join(str(x) for x in v)
        if ctx.mark_requested_dates and entry.get("source") != "owner" and \
                any(f.key == source[5:] and f.type == "date" for f in cfg.lead_fields):
            # "Your visit is on Saturday" must not tell Karthik his visit is
            # agreed when he only asked for it.
            return f"{v}{REQUESTED}"
        return str(v)
    if source == "campaign.name":
        return camp.name if camp else ""
    if source == "campaign.ends_on":
        return f"{camp.ends_at:%d %b %Y}" if camp and camp.ends_at else ""
    if source.startswith("business."):
        return str(getattr(cfg.business, source[9:], "") or "")
    return ""


@dataclass
class Filled:
    """One template, filled for one customer: what Meta gets and what the chat shows."""

    wire: dict
    text: str  # what the customer will read, for previews and the chat history
    header_media_id: str | None
    buttons: list[dict]
    values: dict  # slot key -> the value used


def fill(row: WhatsAppTemplateStatus, mapping: SalesTemplate, ctx: Context, *,
         overrides: dict | None = None) -> Filled:
    """
    Fill every blank. Raises TemplateError("missing_value", ...) naming the
    blank when a value is missing and the owner gave no fallback: a template
    must never go out with an empty blank ("Hello , your  is ready").
    """
    parsed = parse(row)
    variables = {**(mapping.variables or {}), **(overrides or {})}
    lost = missing_slots(parsed, variables)
    if lost:
        raise TemplateError("unmapped", "Choose a value for " + ", ".join(lost) + " first.")
    values: dict[str, str] = {}
    header_media = None
    for slot in parsed.slots:
        spec = variables[slot.key]
        if slot.part == "header" and slot.kind != "text":
            header_media = spec.get("media_id")
            continue
        if spec.get("source") == "fixed":
            value = spec.get("value") or ""
        else:
            value = source_value(spec.get("source") or "", ctx) or spec.get("fallback") or ""
        limit = {"url": URL_PARAM_MAX, "coupon": COUPON_MAX}.get(slot.kind, PARAM_MAX)
        value = clean_value(value, limit)
        if not value:
            what = FIXED_SOURCES.get(spec.get("source") or "", spec.get("source") or "")
            raise TemplateError("missing_value", f"No value for {slot.key} ({what}) for this customer, and no "
                                                 "fallback is set.")
        values[slot.key] = value

    def subst(part: str, text: str) -> str:
        return _VAR.sub(lambda m: values.get(f"{part}.{m.group(1)}", m.group(0)), text or "")

    header = subst("header", parsed.header_text) if parsed.header_format in (None, "TEXT") else ""
    if len(header) > HEADER_TEXT_MAX:
        raise TemplateError("too_long", f"The header would be {len(header)} characters; Meta allows "
                                        f"{HEADER_TEXT_MAX}. Use shorter values.")
    body = subst("body", parsed.body)
    if len(body) > BODY_MAX:
        raise TemplateError("too_long", f"The message would be {len(body)} characters; Meta allows {BODY_MAX}.")

    components: list[dict] = []
    if parsed.header_format in _MEDIA_HEADERS:
        media = _MEDIA_HEADERS[parsed.header_format]
        components.append({"type": "header", "parameters": [{"type": media, media: {"media_ref": header_media}}]})
    elif any(s.part == "header" for s in parsed.slots):
        components.append({"type": "header", "parameters": [
            _text_param(s, values, parsed.named) for s in parsed.slots if s.part == "header"]})
    body_slots = [s for s in parsed.slots if s.part == "body"]
    if body_slots:
        components.append({"type": "body", "parameters": [_text_param(s, values, parsed.named) for s in body_slots]})
    buttons = []
    for b in parsed.buttons:
        i = b["index"]
        if b["type"] == "QUICK_REPLY":
            components.append({"type": "button", "sub_type": "quick_reply", "index": str(i),
                               "parameters": [{"type": "payload", "payload": button_payload(mapping.id, i)}]})
        elif b["type"] == "URL" and f"button.{i}" in values:
            components.append({"type": "button", "sub_type": "url", "index": str(i),
                               "parameters": [{"type": "text", "text": quote(values[f"button.{i}"], safe="")}]})
        elif b["type"] == "COPY_CODE" and f"button.{i}" in values:
            components.append({"type": "button", "sub_type": "copy_code", "index": str(i),
                               "parameters": [{"type": "coupon_code", "coupon_code": values[f"button.{i}"]}]})
        buttons.append({"index": i, "type": b["type"], "title": b["text"]})
    template: dict = {"name": row.name, "language": {"code": row.language}}
    if components:
        template["components"] = components
    wire = {"type": "template", "template": template}
    text = "\n\n".join(p for p in (header, body, parsed.footer) if p)
    return Filled(wire=wire, text=text, header_media_id=header_media, buttons=buttons, values=values)


def _text_param(slot: Slot, values: dict, named: bool) -> dict:
    p = {"type": "text", "text": values[slot.key]}
    if named:
        p["parameter_name"] = slot.name
    return p


def _without_examples(part):
    """
    The template minus Meta's sample values. Customers never see them, and for
    a picture the sample is a temporary link that is different after every
    sync: counting it would make an untouched template look changed.
    """
    if isinstance(part, dict):
        return {k: _without_examples(v) for k, v in part.items() if k != "example"}
    if isinstance(part, list):
        return [_without_examples(v) for v in part]
    return part


def fingerprint(row: WhatsAppTemplateStatus, mapping: SalesTemplate, cfg: SalesConfig,
                overrides: dict | None = None) -> str:
    """
    A short code for exactly what this template says and does right now:
    Meta's wording, category and buttons, what fills each blank, what each
    button does, and the business details it prints. If any of them changes,
    the code changes. Values about one customer (their name, stage, campaign)
    are not in it: they are filled in fresh for each person.
    """
    variables = {**(mapping.variables or {}), **(overrides or {})}
    business = {s: source_value(s, Context(cfg=cfg)) for s in
                sorted({str((v or {}).get("source") or "") for v in variables.values()}) if s.startswith("business.")}
    what = [row.name, row.language, (row.category or "").upper(), row.parameter_format or "positional",
            _without_examples(row.components or [row.body, row.buttons]), row.meta_template_id, variables, mapping.button_actions or {},
            business]
    return hashlib.sha256(json.dumps(what, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def uses_campaign(mapping: SalesTemplate, overrides: dict | None = None) -> bool:
    """Whether the text prints the customer's campaign (its name or end date)."""
    return any(str((v or {}).get("source") or "").startswith("campaign.")
               for v in {**(mapping.variables or {}), **(overrides or {})}.values())


# ---------------------------------------------------------------- buttons coming back


def button_payload(template_id, index: int) -> str:
    """What we attach to a quick-reply button: which business template, which button."""
    return f"st_{uuid.UUID(str(template_id)).hex}_{int(index)}"


def parse_button_payload(payload: str | None) -> tuple[uuid.UUID, int] | None:
    m = re.fullmatch(r"st_([0-9a-f]{32})_(\d{1,2})", payload or "")
    if not m:
        return None
    return uuid.UUID(m.group(1)), int(m.group(2))


@dataclass
class TemplateButton:
    id: str
    title: str
    action: dict
    template_name: str


# "Stop by the shop" is an invitation, so "stop" alone is not enough.
_LEAVING = re.compile(r"\b(stop (all|the|these|this|sending|receiving|getting|promo\w*|offers?|marketing|messag\w*|updates?)"
                      r"|unsubscribe|opt[ -]?out|no (more )?(offers|promotions|messages))\b", re.IGNORECASE)
LEAVING_ACTIONS = ("stop_promotions", "opt_out")


def reads_as_leaving(title: str | None) -> bool:
    """Whether a button's own words promise to stop messages ("Stop promotions")."""
    from app.services.sales.decision import is_stop

    return bool(_LEAVING.search(title or "")) or is_stop(title)


def default_action(title: str | None) -> dict:
    """
    What a button does when the owner chose nothing.

    A customer who taps "Stop promotions" has been promised that they stop.
    If the owner never looked at that setting, the assistant used to answer
    the tap with a chat reply and the offers kept coming.
    """
    return {"type": "stop_promotions" if reads_as_leaving(title) else "ask_ai"}


async def find_button(db, agent_id, payload: str | None, title: str | None) -> TemplateButton | None:
    """The template button a customer tapped, in THIS business's templates only."""
    found = parse_button_payload(payload)
    if found is None:
        return None
    tid, index = found
    mapping = (await db.execute(select(SalesTemplate).where(SalesTemplate.id == tid,
                                                            SalesTemplate.agent_id == agent_id))).scalar_one_or_none()
    if mapping is None:
        return None
    action = (mapping.button_actions or {}).get(str(index)) or default_action(title)
    return TemplateButton(payload or "", title or f"button {index + 1}", dict(action), mapping.name)


def preview_context_for(cfg: SalesConfig) -> Context:
    """A made-up customer for previews when none is chosen. Clearly fake."""
    contact = SalesContact(wa_id="sim-preview", profile_name="Priya (example)")
    return Context(cfg=cfg, contact=contact)


def example_view(parsed: Parsed) -> str:
    """The template with Meta's own example values, when the owner has mapped nothing yet."""
    values = {s.key: s.example or f"[{s.key}]" for s in parsed.slots}

    def subst(part, text):
        return _VAR.sub(lambda m: values.get(f"{part}.{m.group(1)}", m.group(0)), text or "")

    header = subst("header", parsed.header_text) if parsed.header_format in (None, "TEXT") else (
        f"[{(parsed.header_format or '').lower()}]" if parsed.header_format else "")
    return "\n\n".join(p for p in (header, subst("body", parsed.body), parsed.footer) if p)
