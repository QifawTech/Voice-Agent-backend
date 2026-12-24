"""
Sales Assistant — the owner's own messages and reply buttons.

The problem: some answers should be exactly the owner's words
-------------------------------------------------------------
"Welcome to Kanchi Silks! Tap a button below" with [Price list] [Visit us]
[Ask a question] is the same every time. Asking an AI to produce it costs money,
takes seconds, and may change the wording. So the owner writes it once, and
the assistant sends it as written.

Buttons are WhatsApp's "reply buttons": at most 3 per message, each title at
most 20 characters. When Priya taps one, WhatsApp tells us the button's id,
not its title. So each button gets an id once, when it is created, and keeps
it forever. Renaming "Price list" to "Our prices" does not change the id, and
a tap on yesterday's message still finds the right action.

A button does one of these, with no AI unless the action is "ask_ai":

    send_saved_message  send another saved message
    send_text           send a short fixed text
    send_media          send an uploaded photo or PDF
    send_link           send a link
    ask_ai              hand the conversation to the AI, with extra
                        instructions (e.g. "help them choose a size")
    request_human       tell the customer someone will reply; flag the chat
    opt_out             the customer does not want more messages
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select

from app.models.sales import SalesMedia, SalesSavedMessage
from app.services.sales.config import render

MAX_BUTTONS = 3
BUTTON_TITLE_MAX = 20
BODY_MAX = 1024  # interactive message body limit; plain text allows 4096
ActionType = Literal[
    "send_saved_message", "send_text", "send_media", "send_link", "ask_ai", "request_human", "opt_out"
]


def new_button_id() -> str:
    return f"sb_{secrets.token_hex(6)}"


class ButtonAction(BaseModel):
    type: ActionType
    saved_message_id: str | None = None
    text: str | None = Field(default=None, max_length=1024)
    media_id: str | None = None
    url: str | None = Field(default=None, max_length=500)
    instructions: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _needs(self) -> "ButtonAction":
        need = {
            "send_saved_message": ("saved_message_id", "which saved message to send"),
            "send_text": ("text", "the text to send"),
            "send_media": ("media_id", "which photo or PDF to send"),
            "send_link": ("url", "the link"),
        }.get(self.type)
        if need and not getattr(self, need[0]):
            raise ValueError(f"A '{self.type}' button needs {need[1]}.")
        if self.url and not self.url.lower().startswith(("https://", "http://")):
            raise ValueError("A link must start with https:// or http://.")
        return self


class Button(BaseModel):
    # Empty for a new button: one is made on save and never changes after.
    id: str = ""
    title: str = Field(min_length=1, max_length=BUTTON_TITLE_MAX)
    action: ButtonAction

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("A button needs a title.")
        return v


class SavedMessageIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    body: str = Field(min_length=1, max_length=4096)
    media_id: str | None = None
    link_url: str = Field(default="", max_length=500)
    buttons: list[Button] = Field(default_factory=list)

    @model_validator(mode="after")
    def _shape(self) -> "SavedMessageIn":
        self.name = self.name.strip()
        if len(self.buttons) > MAX_BUTTONS:
            raise ValueError(f"WhatsApp allows at most {MAX_BUTTONS} reply buttons on one message.")
        titles = [b.title.casefold() for b in self.buttons]
        if len(set(titles)) != len(titles):
            raise ValueError("Two buttons have the same title. WhatsApp needs them to differ.")
        if self.buttons and len(self.body) > BODY_MAX:
            raise ValueError(f"A message with buttons can be at most {BODY_MAX} characters.")
        if self.link_url and not self.link_url.lower().startswith(("https://", "http://")):
            raise ValueError("The link must start with https:// or http://.")
        return self


def assign_button_ids(new: list[Button], old: list[dict] | None) -> list[dict]:
    """
    Keep each existing button's id; give new buttons a fresh one.

    A button sent from the dashboard with an id that this message never had
    is treated as new: an id cannot be copied from another message, so one
    tap can never trigger two different messages' actions.
    """
    known = {b.get("id") for b in old or [] if b.get("id")}
    out = []
    for b in new:
        bid = b.id if b.id in known else new_button_id()
        out.append({"id": bid, "title": b.title, "action": b.action.model_dump(exclude_none=True)})
    return out


async def check_references(db, agent_id, payload: SavedMessageIn, *, self_id=None) -> None:
    """Every id a message points at must belong to the same business."""
    media_ids = {payload.media_id} if payload.media_id else set()
    saved_ids = set()
    for b in payload.buttons:
        if b.action.media_id:
            media_ids.add(b.action.media_id)
        if b.action.saved_message_id:
            saved_ids.add(b.action.saved_message_id)
    for mid in media_ids:
        if not await media_of(db, agent_id, mid):
            raise ValueError("That photo or PDF is not one of this business's uploads.")
    for sid in saved_ids:
        if self_id and str(sid) == str(self_id):
            raise ValueError("A button cannot send the message it is on.")
        if not await saved_of(db, agent_id, sid):
            raise ValueError("A button points at a saved message that does not exist.")


async def media_of(db, agent_id, media_id) -> SalesMedia | None:
    try:
        mid = uuid.UUID(str(media_id))
    except ValueError:
        return None
    return (
        await db.execute(select(SalesMedia).where(SalesMedia.id == mid, SalesMedia.agent_id == agent_id))
    ).scalar_one_or_none()


async def saved_of(db, agent_id, saved_id) -> SalesSavedMessage | None:
    try:
        sid = uuid.UUID(str(saved_id))
    except ValueError:
        return None
    return (
        await db.execute(
            select(SalesSavedMessage).where(SalesSavedMessage.id == sid, SalesSavedMessage.agent_id == agent_id)
        )
    ).scalar_one_or_none()


@dataclass(frozen=True)
class FoundButton:
    saved_message_id: str
    saved_message_name: str
    id: str
    title: str
    action: dict


async def find_button(db, agent_id, button_id: str | None) -> FoundButton | None:
    """The button a customer tapped, in THIS business's saved messages only."""
    if not button_id or not button_id.startswith("sb_"):
        return None
    rows = (
        await db.execute(select(SalesSavedMessage).where(SalesSavedMessage.agent_id == agent_id))
    ).scalars().all()
    for row in rows:
        for b in row.buttons or []:
            if b.get("id") == button_id:
                return FoundButton(str(row.id), row.name, b["id"], b.get("title", ""), b.get("action") or {})
    return None


# ---------------------------------------------------------------- on the wire


def build_wire(
    row: SalesSavedMessage,
    media: SalesMedia | None,
    *,
    business_name: str,
    customer_name: str | None,
) -> tuple[dict, str, dict]:
    """
    The message as Meta expects it, plus its kind and a record for the chat.

    Media is referenced by our own id ("media_ref"). The real Meta media id
    is filled in at send time by outbound.py, which uploads the file once and
    reuses the id until it expires.
    """
    body = render(row.body, business_name=business_name, customer_name=customer_name)
    if row.link_url:
        body = f"{body}\n{row.link_url}"
    buttons = row.buttons or []
    record = {
        "saved_message_id": str(row.id),
        "saved_message_name": row.name,
        "buttons": [{"id": b["id"], "title": b["title"]} for b in buttons],
    }
    if media is not None:
        record["media"] = {"id": str(media.id), "kind": media.kind, "filename": media.filename}

    if buttons:
        interactive: dict = {
            "type": "button",
            "body": {"text": body[:BODY_MAX]},
            "action": {"buttons": [
                {"type": "reply", "reply": {"id": b["id"], "title": b["title"][:BUTTON_TITLE_MAX]}}
                for b in buttons
            ]},
        }
        if media is not None:
            header_media = {"media_ref": str(media.id)}
            if media.kind == "document":
                header_media["filename"] = media.filename
            interactive["header"] = {"type": media.kind, media.kind: header_media}
        return {"type": "interactive", "interactive": interactive}, "interactive", record

    if media is not None:
        part = {"media_ref": str(media.id), "caption": body[:1024]}
        if media.kind == "document":
            part["filename"] = media.filename
        return {"type": media.kind, media.kind: part}, media.kind, record

    return {"type": "text", "text": {"preview_url": bool(row.link_url), "body": body[:4096]}}, "text", record


def media_wire(media: SalesMedia, caption: str | None = None) -> tuple[dict, str, dict]:
    part: dict = {"media_ref": str(media.id)}
    if caption:
        part["caption"] = caption[:1024]
    if media.kind == "document":
        part["filename"] = media.filename
    record = {"media": {"id": str(media.id), "kind": media.kind, "filename": media.filename}}
    return {"type": media.kind, media.kind: part}, media.kind, record


def link_wire(url: str, text: str | None) -> tuple[dict, str, dict]:
    body = f"{text}\n{url}" if text else url
    return {"type": "text", "text": {"preview_url": True, "body": body[:4096]}}, "text", {"link": url}
