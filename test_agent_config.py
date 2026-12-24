"""
Tests for Agent config — each agent's own WhatsApp, email and phone details.

The problem these guard against: a clinic saves its own WhatsApp number, and
Amma's 9pm tablet reminder still goes out from the platform's number — or
worse, the clinic's password ends up readable in the database or in the
browser.

No database, no mail server, no Meta account, no phone line. Rows are built in
memory and the network is faked, so these prove the decisions: what is
encrypted, what is shown back, which details a send uses, and when it refuses.

Run:

    python test_agent_config.py

Exits non-zero if any check fails, so it is safe to wire into CI.
"""

import asyncio
import hashlib
import hmac
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import testenv  # noqa: E402,F401  Must precede every app import: no real .env, no real network.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:5432/none")
os.environ.setdefault("SECRET_KEY", "test-secret-not-used")
os.environ["ENCRYPTION_KEY"] = "test-encryption-key-for-agent-config"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.config import get_settings  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.channel_setting import ChannelSetting  # noqa: E402
from app.models.occurrence import Occurrence  # noqa: E402
from app.models.person import Person  # noqa: E402
from app.models.reminder import Reminder  # noqa: E402
from app.routes.whatsapp import signature_ok  # noqa: E402
from app.services import channel_settings as cs  # noqa: E402
from app.services import message_builder  # noqa: E402
from app.services import phone_lines  # noqa: E402
from app.services.channels import readiness  # noqa: E402
from app.services.channels import email as email_module  # noqa: E402
from app.services.channels.email import EmailChannel  # noqa: E402
from app.services.channels.voice import VoiceChannel  # noqa: E402
from app.services.channels.whatsapp import WhatsAppChannel  # noqa: E402

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


# Every platform setting this file touches, emptied, so a developer's own
# .env cannot make a check pass or fail by accident.
_PLATFORM_KEYS = (
    "SMTP_HOST", "SMTP_FROM", "SMTP_USERNAME", "SMTP_PASSWORD",
    "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_ACCESS_TOKEN",
    "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN",
    "SIP_OUTBOUND_TRUNK_ID", "SIP_FROM_NUMBER",
)


def platform(**values):
    for key in _PLATFORM_KEYS:
        os.environ[key] = ""
    for key, value in values.items():
        os.environ[key] = value
    get_settings.cache_clear()


# ---------------------------------------------------------------- fixtures


def clinic_agent():
    agent = Agent()
    agent.id = uuid.uuid4()
    agent.account_id = uuid.uuid4()
    agent.type = "nudge"
    agent.name = "Lotus Clinic"
    agent.slug = "lotus"
    agent.voice_config = {}
    agent.channel_settings = []
    return agent


def row_for(agent, channel, values, enabled=True):
    row = ChannelSetting(agent_id=agent.id, channel=channel, config={}, is_enabled=enabled)
    cs.apply_update(row, is_enabled=enabled, values=values)
    row.updated_at = datetime.now(timezone.utc)
    agent.channel_settings.append(row)
    return row


def amma(email="amma.son@example.com"):
    person = Person()
    person.id = uuid.uuid4()
    person.name = "Amma"
    person.phone = "+919840000000"
    person.whatsapp = None
    person.email = email
    person.language = "tamil"
    person.timezone = "Asia/Kolkata"
    person.opted_out_at = None
    return person


def tablet_reminder(person, agent):
    reminder = Reminder()
    reminder.id = uuid.uuid4()
    reminder.agent_id = agent.id
    reminder.agent = agent
    reminder.person_id = person.id
    reminder.title = "BP tablet"
    reminder.category = "medicine"
    reminder.notes = None
    reminder.timezone = "Asia/Kolkata"
    reminder.channel_ladder = ["call", "whatsapp", "email"]
    reminder.max_attempts = 3
    return reminder


def tonight(reminder):
    occurrence = Occurrence()
    occurrence.id = uuid.uuid4()
    occurrence.reminder_id = reminder.id
    occurrence.due_at = datetime(2026, 11, 20, 15, 30, tzinfo=timezone.utc)
    occurrence.local_due_at = datetime(2026, 11, 20, 21, 0)
    occurrence.offset_days = None
    occurrence.status = "claimed"
    occurrence.attempt_no = 0
    occurrence.attempts_made = 0
    occurrence.reminder = reminder
    return occurrence


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, json=None, headers=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        return self.response


# ---------------------------------------------------------------- tests


def test_secrets_are_encrypted():
    print("\n1. Passwords and tokens are stored encrypted, never in plain JSON")
    agent = clinic_agent()
    row = row_for(agent, "email", {
        "host": "smtp.lotus.in", "port": 587, "username": "rem@lotus.in",
        "password": "s3cret-pass", "from_address": "rem@lotus.in",
    })
    check("the password is not in config", "password" not in (row.config or {}))
    check("the ciphertext does not contain the password",
          "s3cret-pass" not in (row.secrets_encrypted or ""))
    check("the ciphertext is a Fernet token", (row.secrets_encrypted or "").startswith("gAAAAA"))
    check("plain values are kept as typed", row.config.get("host") == "smtp.lotus.in")


def test_public_view_hides_secrets():
    print("\n2. The dashboard sees 'saved', never the value")
    agent = clinic_agent()
    row = row_for(agent, "whatsapp", {
        "phone_number_id": "1098765", "access_token": "EAA-clinic-token",
        "app_secret": "clinic-app-secret",
    })
    view = cs.public_view("whatsapp", row)
    flat = json.dumps(view)
    check("no token anywhere in the response", "EAA-clinic-token" not in flat)
    check("no app secret anywhere in the response", "clinic-app-secret" not in flat)
    check("the token reads as saved", view["secrets_saved"]["access_token"] is True)
    check("the verify token reads as not saved", view["secrets_saved"]["verify_token"] is False)
    check("the phone number id is shown", view["values"]["phone_number_id"] == "1098765")
    check("status is 'own'", view["status"] == "own", view["status"])


def test_blank_secret_keeps_old():
    print("\n3. Fixing a typo does not wipe the saved password")
    agent = clinic_agent()
    row = row_for(agent, "email", {
        "host": "smtp.lotus.in", "password": "first-pass", "from_address": "rem@lotus.in",
    })
    cs.apply_update(row, is_enabled=True, values={"host": "smtp2.lotus.in", "password": ""})
    resolved = cs.resolve("email", agent)
    check("the host changed", resolved.settings.host == "smtp2.lotus.in")
    check("the password survived a blank box", resolved.settings.password == "first-pass")
    cs.apply_update(row, is_enabled=True, values={"password": "second-pass"})
    check("typing a new one replaces it", cs.resolve("email", agent).settings.password == "second-pass")


def test_validation():
    print("\n4. Values that cannot work are refused with a sentence")

    def refused(channel, values, enabled=True):
        row = ChannelSetting(agent_id=uuid.uuid4(), channel=channel, config={}, is_enabled=enabled)
        try:
            cs.apply_update(row, is_enabled=enabled, values=values)
        except cs.SettingsError as exc:
            return str(exc)
        return None

    check("switching on email with no host is refused",
          "SMTP server" in (refused("email", {"from_address": "a@b.in"}) or ""))
    check("WhatsApp with no token is refused",
          "Access token" in (refused("whatsapp", {"phone_number_id": "1"}) or ""))
    check("a bad from address is refused", refused("email", {"host": "h", "from_address": "nope"}))
    check("a bad caller number is refused", refused("call", {"from_number": "12"}))
    check("an unknown field is refused", refused("email", {"host": "h", "from_address": "a@b.in", "colour": "red"}))
    check("a port out of range is refused", refused("email", {"host": "h", "from_address": "a@b.in", "port": 99999}))
    check("a half-filled form can be saved while switched off",
          refused("whatsapp", {"phone_number_id": "1"}, enabled=False) is None)
    check("a ten-digit number is read as Indian", cs.normalise_phone("98410 00000") == "+919841000000")
    check("a 0-prefixed number is read as Indian", cs.normalise_phone("098410 00000") == "+919841000000")


def test_resolution_order():
    print("\n5. Own details first, then the platform's, then nothing")
    platform(SMTP_HOST="smtp.platform.in", SMTP_FROM="noreply@platform.in")
    agent = clinic_agent()
    check("no row → the platform mailbox",
          cs.resolve("email", agent).source == "platform")

    row = row_for(agent, "email", {"host": "smtp.lotus.in", "from_address": "rem@lotus.in"})
    resolved = cs.resolve("email", agent)
    check("own row → the clinic's mailbox", resolved.source == "agent")
    check("and the clinic's from address", resolved.settings.from_address == "rem@lotus.in")

    cs.apply_update(row, is_enabled=False, values={})
    check("switched off → back to the platform, details kept",
          cs.resolve("email", agent).source == "platform" and row.config.get("host") == "smtp.lotus.in")

    platform()
    resolved = cs.resolve("email", agent)
    check("switched off and no platform → not ready", not resolved.ready)
    check("and it says where to fix it", "Agent config" in (resolved.reason or ""), resolved.reason)

    view = cs.public_view("email", row)
    check("the dashboard shows 'off'", view["status"] == "off", view["status"])


def test_unreadable_secret_never_falls_back():
    print("\n6. A secret the server cannot read is reported, not swapped for the platform's")
    platform(WHATSAPP_PHONE_NUMBER_ID="platform-id", WHATSAPP_ACCESS_TOKEN="platform-token")
    agent = clinic_agent()
    row = row_for(agent, "whatsapp", {"phone_number_id": "clinic-id", "access_token": "clinic-token"})
    row.secrets_encrypted = "gAAAAA-this-was-encrypted-with-another-key"

    resolved = cs.resolve("whatsapp", agent)
    check("not ready", not resolved.ready)
    check("does not quietly use the platform number", resolved.settings is None)
    check("says to type it again", "Type it in again" in (resolved.reason or ""), resolved.reason)
    check("the dashboard shows 'broken'", cs.public_view("whatsapp", row)["status"] == "broken")

    cs.apply_update(row, is_enabled=True, values={"access_token": "fresh-token"})
    check("saving a new token recovers it", cs.resolve("whatsapp", agent).settings.access_token == "fresh-token")


async def test_email_sends_from_clinic():
    print("\n7. A reminder email goes out from the clinic's mailbox")
    platform(SMTP_HOST="smtp.platform.in", SMTP_FROM="noreply@platform.in")
    agent = clinic_agent()
    row_for(agent, "email", {
        "host": "smtp.lotus.in", "port": 465, "username": "rem@lotus.in",
        "password": "clinic-pass", "from_address": "rem@lotus.in", "from_name": "Lotus Clinic",
    })
    person = amma()
    reminder = tablet_reminder(person, agent)
    occurrence = tonight(reminder)

    sent = []

    async def fake_send(mail, **kwargs):
        sent.append((mail, kwargs))

    real = email_module.aiosmtplib.send
    email_module.aiosmtplib.send = fake_send
    try:
        message = message_builder.build(reminder=reminder, person=person, occurrence=occurrence, channel="email")
        result = await EmailChannel().send(person=person, reminder=reminder, occurrence=occurrence, message=message)
        await EmailChannel().send_plain(to_address="owner@lotus.in", message=message, reminder=reminder)
    finally:
        email_module.aiosmtplib.send = real

    check("sent", result.ok, result.error)
    mail, kwargs = sent[0]
    check("through the clinic's server", kwargs["hostname"] == "smtp.lotus.in")
    check("with the clinic's password", kwargs["password"] == "clinic-pass")
    check("from the clinic's address", "rem@lotus.in" in mail["From"] and "Lotus Clinic" in mail["From"])
    check("port 465 uses TLS from the start", kwargs["use_tls"] is True and kwargs["start_tls"] is False)
    check("the missed-reminder notice uses the same mailbox", sent[1][1]["hostname"] == "smtp.lotus.in")


async def test_whatsapp_sends_from_clinic():
    print("\n8. A WhatsApp goes out from the clinic's number")
    platform(WHATSAPP_PHONE_NUMBER_ID="platform-id", WHATSAPP_ACCESS_TOKEN="platform-token")
    agent = clinic_agent()
    row_for(agent, "whatsapp", {"phone_number_id": "clinic-id", "access_token": "clinic-token"})
    person = amma()
    reminder = tablet_reminder(person, agent)
    occurrence = tonight(reminder)

    client = FakeClient(FakeResponse(200, {"messages": [{"id": "wamid.1"}]}))
    channel = WhatsAppChannel(client_factory=lambda: client)
    check("ready for this reminder", readiness(channel, reminder)[0])
    message = message_builder.build(reminder=reminder, person=person, occurrence=occurrence, channel="whatsapp")
    result = await channel.send(person=person, reminder=reminder, occurrence=occurrence, message=message)

    check("sent", result.ok, result.error)
    check("posted to the clinic's number id", "/clinic-id/messages" in client.calls[0]["url"], client.calls[0]["url"])
    check("with the clinic's token", client.calls[0]["headers"]["Authorization"] == "Bearer clinic-token")

    other = clinic_agent()  # no settings of its own
    client2 = FakeClient(FakeResponse(200, {"messages": [{"id": "wamid.2"}]}))
    reminder2 = tablet_reminder(person, other)
    await WhatsAppChannel(client_factory=lambda: client2).send(
        person=person, reminder=reminder2, occurrence=tonight(reminder2), message=message)
    check("another agent still uses the platform number", "/platform-id/messages" in client2.calls[0]["url"])


def test_call_settings():
    print("\n9. A call shows the clinic's number, on the platform's line")
    platform()
    agent = clinic_agent()
    row_for(agent, "call", {"from_number": "044 2345 6789"})
    person = amma()
    reminder = tablet_reminder(person, agent)

    ready, reason = VoiceChannel().readiness_for(reminder)
    check("no phone line anywhere → not ready", not ready)
    check("and it says the line is missing", "SIP_OUTBOUND_TRUNK_ID" in (reason or ""), reason)

    platform(SIP_OUTBOUND_TRUNK_ID="ST_platform", SIP_FROM_NUMBER="+918000000000")
    resolved = cs.resolve("call", agent)
    check("the platform line is used", resolved.settings.trunk_id == "ST_platform")
    check("with the clinic's caller number", resolved.settings.from_number == "+914423456789",
          resolved.settings.from_number)


def test_engine_readiness_with_fakes():
    print("\n10. Test fakes that only know is_configured() still work")

    class OldFake:
        name, provider = "email", "fake"

        def __init__(self, ok):
            self.ok = ok

        def is_configured(self):
            return self.ok

    check("a configured fake is ready", readiness(OldFake(True), None) == (True, None))
    check("an unconfigured fake is skipped with a reason", readiness(OldFake(False), None)[1])


def test_webhook_accepts_clinic_app():
    print("\n11. A 'Done' tap from the clinic's own Meta app is trusted")
    platform(WHATSAPP_APP_SECRET="platform-secret", WHATSAPP_VERIFY_TOKEN="platform-verify")
    agent = clinic_agent()
    row = row_for(agent, "whatsapp", {
        "phone_number_id": "clinic-id", "access_token": "t",
        "app_secret": "clinic-secret", "verify_token": "clinic-verify",
    })
    verify, secrets = cs.webhook_secrets([row])
    check("both verify tokens are accepted", verify == ["platform-verify", "clinic-verify"])

    body = b'{"entry": []}'
    header = "sha256=" + hmac.new(b"clinic-secret", body, hashlib.sha256).hexdigest()
    check("a body signed by the clinic's app passes", any(signature_ok(body, header, s) for s in secrets))
    forged = "sha256=" + hmac.new(b"guess", body, hashlib.sha256).hexdigest()
    check("a forged signature still fails", not any(signature_ok(body, forged, s) for s in secrets))

    row.is_enabled = False
    check("a switched-off row adds nothing", cs.webhook_secrets([row])[1] == ["platform-secret"])


# ---------------------------------------------------------------- own phone line


class FakeSip:
    """Stands in for the call server's SIP service. Remembers every line."""

    def __init__(self):
        self.trunks = {}
        self.created = []
        self.deleted = []
        self.fail_create = None
        self.fail_delete = None
        self.fail_list = None

    async def create_sip_outbound_trunk(self, request):
        if self.fail_create:
            raise self.fail_create
        trunk_id = f"ST_clinic_{len(self.created) + 1}"
        self.trunks[trunk_id] = request.trunk
        self.created.append((trunk_id, request.trunk))
        return SimpleNamespace(sip_trunk_id=trunk_id)

    async def delete_sip_trunk(self, request):
        if self.fail_delete:
            raise self.fail_delete
        self.deleted.append(request.sip_trunk_id)
        self.trunks.pop(request.sip_trunk_id, None)
        return SimpleNamespace()

    async def list_sip_outbound_trunk(self, request):
        if self.fail_list:
            raise self.fail_list
        wanted = set(request.trunk_ids) or set(self.trunks)
        return SimpleNamespace(
            items=[SimpleNamespace(sip_trunk_id=t) for t in self.trunks if t in wanted]
        )


class FakeLiveKit:
    def __init__(self, sip):
        self.sip = sip
        self.closed = False

    async def aclose(self):
        self.closed = True


def fake_call_server():
    sip = FakeSip()
    clients = []

    def factory():
        client = FakeLiveKit(sip)
        clients.append(client)
        return client

    phone_lines.use_api(factory)
    return sip, clients


OWN_LINE = {
    "from_number": "044 2345 6789",
    "line": "own",
    "sip_address": "sip:sip.voicelink.in:5060",
    "sip_username": "lotus01",
    "sip_password": "carrier-pass",
}


async def save_call(agent, row, values, enabled=True):
    """What the PUT route does for calls, minus the database."""
    cs.apply_update(row, is_enabled=enabled, values=values)
    change = await phone_lines.prepare(row, agent.id, now=datetime.now(timezone.utc))
    await phone_lines.finish(change)
    return change


def test_own_line_validation():
    print("\n12. An own phone line needs what the carrier gave you")

    def refused(values):
        row = ChannelSetting(agent_id=uuid.uuid4(), channel="call", config={}, is_enabled=True)
        try:
            cs.apply_update(row, is_enabled=True, values=values)
        except cs.SettingsError as exc:
            return str(exc)
        return None

    check("own line with no address is refused",
          "Carrier SIP address" in (refused({"from_number": "9841000000", "line": "own"}) or ""))
    check("a username with no password is refused",
          "both" in (refused({**OWN_LINE, "sip_password": None}) or ""))
    check("no username and no password is allowed (carriers that trust the address)",
          refused({"from_number": "9841000000", "line": "own", "sip_address": "sip.voicelink.in"}) is None)
    check("an address with spaces is refused", refused({**OWN_LINE, "sip_address": "sip voicelink in"}))
    check("an unknown transport is refused", refused({**OWN_LINE, "sip_transport": "carrier-pigeon"}))
    check("an unknown line choice is refused", refused({**OWN_LINE, "line": "borrowed"}))
    check("the phone line id cannot be typed in",
          "filled in by the server" in (refused({**OWN_LINE, "outbound_trunk_id": "ST_typed"}) or ""))

    row = ChannelSetting(agent_id=uuid.uuid4(), channel="call", config={}, is_enabled=True)
    cs.apply_update(row, is_enabled=True, values=OWN_LINE)
    check("the 'sip:' prefix a carrier page shows is dropped",
          row.config["sip_address"] == "sip.voicelink.in:5060", row.config["sip_address"])
    check("transport defaults to UDP", cs.public_view("call", row)["values"]["sip_transport"] == "udp")


async def test_own_line_connects():
    print("\n13. Saving an own line registers it, and calls use it")
    platform(SIP_OUTBOUND_TRUNK_ID="ST_platform", SIP_FROM_NUMBER="+918000000000")
    sip, clients = fake_call_server()
    agent = clinic_agent()
    row = ChannelSetting(agent_id=agent.id, channel="call", config={}, is_enabled=True)
    agent.channel_settings.append(row)

    change = await save_call(agent, row, OWN_LINE)
    check("one line registered", len(sip.created) == 1, sip.created)
    trunk_id, trunk = sip.created[0]
    check("at the carrier's address", trunk.address == "sip.voicelink.in:5060")
    check("logging in with the carrier's username", trunk.auth_username == "lotus01")
    check("and the carrier's password", trunk.auth_password == "carrier-pass")
    check("allowed to show the clinic's number", list(trunk.numbers) == ["+914423456789"], list(trunk.numbers))
    check("over UDP", trunk.transport == phone_lines.api.SIP_TRANSPORT_UDP)
    check("labelled with the agent it belongs to", str(agent.id) in trunk.metadata)
    check("the id is written on the row", row.config.get("outbound_trunk_id") == trunk_id)
    check("nothing to remove the first time", change.retire is None)
    check("every client was closed", all(c.closed for c in clients))

    resolved = cs.resolve("call", agent)
    check("a reminder call uses the clinic's line, not the platform's",
          resolved.settings.trunk_id == trunk_id, resolved.settings.trunk_id)
    check("showing the clinic's number", resolved.settings.from_number == "+914423456789")

    view = cs.public_view("call", row)
    check("the dashboard shows the line id", view["values"]["outbound_trunk_id"] == trunk_id)
    check("and when it was connected", bool(view["values"]["line_connected_at"]))
    check("and 'Using your details'", view["status"] == "own", view["status"])
    check("the password is only 'saved'", view["secrets_saved"] == {"sip_password": True})
    check("the fingerprint never reaches the dashboard", "line_fingerprint" not in view["values"])
    check("the password is not in the plain settings", "carrier-pass" not in json.dumps(row.config))

    await save_call(agent, row, {"sip_password": ""})
    check("saving again with nothing changed registers nothing new", len(sip.created) == 1)

    old = trunk_id
    await save_call(agent, row, {"sip_password": "new-carrier-pass"})
    check("a new password registers a new line", len(sip.created) == 2)
    new = row.config["outbound_trunk_id"]
    check("the row points at the new line", new != old and new == sip.created[1][0])
    check("and the old line is removed", sip.deleted == [old], sip.deleted)
    check("the new line carries the new password", sip.trunks[new].auth_password == "new-carrier-pass")

    await save_call(agent, row, {"from_number": "044 9999 0000"})
    check("a new caller number registers a new line too", len(sip.created) == 3)
    check("allowed to show the new number",
          list(sip.trunks[row.config["outbound_trunk_id"]].numbers) == ["+914499990000"])


async def test_own_line_failures():
    print("\n14. When the call server says no, nothing changes")
    platform(SIP_OUTBOUND_TRUNK_ID="ST_platform")
    sip, _ = fake_call_server()
    agent = clinic_agent()
    row = ChannelSetting(agent_id=agent.id, channel="call", config={}, is_enabled=True)
    agent.channel_settings.append(row)

    class TwirpLike(Exception):
        def __init__(self, message):
            super().__init__(message)
            self.message = message

    sip.fail_create = TwirpLike("invalid address")
    cs.apply_update(row, is_enabled=True, values=OWN_LINE)
    try:
        await phone_lines.prepare(row, agent.id, now=datetime.now(timezone.utc))
        error = None
    except phone_lines.LineError as exc:
        error = str(exc)
    check("a refused line is a sentence for the owner",
          error and "would not accept this phone line: invalid address" in error, error)
    check("no line id is written", "outbound_trunk_id" not in row.config)

    sip.fail_create = ConnectionRefusedError("connection refused")
    try:
        await phone_lines.prepare(row, agent.id, now=datetime.now(timezone.utc))
        error = None
    except phone_lines.LineError as exc:
        error = str(exc)
    check("an unreachable call server says so", error and "could not be reached" in error, error)
    check("and says nothing was changed", error and "nothing was changed" in error)

    resolved = cs.resolve("call", agent)
    check("an own line that never connected cannot place calls", not resolved.ready)
    check("and does not borrow the platform's line", resolved.settings is None)
    view = cs.public_view("call", row)
    check("the dashboard shows it needs attention", view["status"] == "broken", view["status"])
    check("with a sentence saying how to fix it", "Press Save" in (view["note"] or ""), view["note"])

    sip.fail_create = None
    change = await phone_lines.prepare(row, agent.id, now=datetime.now(timezone.utc))
    await phone_lines.undo(change)
    check("a failed commit removes the line it registered", sip.deleted == [change.created], sip.deleted)

    sip.fail_delete = RuntimeError("server hiccup")
    check("a failed removal does not raise", await phone_lines.unregister("ST_clinic_9") is False)
    sip.fail_delete = RuntimeError("twirp error not_found: trunk not found")
    check("a line already gone counts as removed", await phone_lines.unregister("ST_clinic_9") is True)


async def test_own_line_switched_off():
    print("\n15. Going back to the platform line removes the clinic's line")
    platform(SIP_OUTBOUND_TRUNK_ID="ST_platform", SIP_FROM_NUMBER="+918000000000")
    sip, _ = fake_call_server()
    agent = clinic_agent()
    row = ChannelSetting(agent_id=agent.id, channel="call", config={}, is_enabled=True)
    agent.channel_settings.append(row)

    await save_call(agent, row, OWN_LINE)
    first = row.config["outbound_trunk_id"]
    await save_call(agent, row, {"line": "platform"})
    check("the clinic's line is removed", sip.deleted == [first], sip.deleted)
    check("the row no longer names it", "outbound_trunk_id" not in row.config)
    check("calls go out on the platform line", cs.resolve("call", agent).settings.trunk_id == "ST_platform")
    check("the carrier details are kept for later", row.config.get("sip_address") == "sip.voicelink.in:5060")

    await save_call(agent, row, {"line": "own"})
    check("switching back registers it again", len(sip.created) == 2)

    second = row.config["outbound_trunk_id"]
    await save_call(agent, row, {}, enabled=False)
    check("switching own details off removes the line too", second in sip.deleted)

    await save_call(agent, row, {}, enabled=True)
    check("and switching them on connects it again", len(sip.created) == 3)


async def test_lines_never_removed():
    print("\n16. Lines this page did not register are never removed")
    platform(SIP_OUTBOUND_TRUNK_ID="ST_platform")
    sip, _ = fake_call_server()
    agent = clinic_agent()

    legacy = ChannelSetting(
        agent_id=agent.id, channel="call", is_enabled=True,
        config={"from_number": "+914423456789", "outbound_trunk_id": "ST_typed_by_hand"},
    )
    agent.channel_settings.append(legacy)
    check("a hand-typed line id is still used", cs.resolve("call", agent).settings.trunk_id == "ST_typed_by_hand")
    check("but never counted as ours to remove", phone_lines.managed_trunk(legacy) is None)
    change = await phone_lines.prepare(legacy, agent.id, now=datetime.now(timezone.utc))
    check("saving it does not touch the call server", change == phone_lines.LineChange(None, None) and not sip.created)

    platform_row = ChannelSetting(
        agent_id=agent.id, channel="call", is_enabled=True,
        config={"outbound_trunk_id": "ST_platform", "line_fingerprint": "x"},
    )
    check("the platform's own line is never ours to remove", phone_lines.managed_trunk(platform_row) is None)
    check("and unregister refuses it outright", await phone_lines.unregister("ST_platform") is False)
    check("nothing was deleted", sip.deleted == [], sip.deleted)


async def test_own_line_check():
    print("\n17. The test button asks the call server, and rings nobody")
    platform()
    sip, _ = fake_call_server()
    agent = clinic_agent()
    row = ChannelSetting(agent_id=agent.id, channel="call", config={}, is_enabled=True)
    agent.channel_settings.append(row)
    await save_call(agent, row, OWN_LINE)
    trunk_id = row.config["outbound_trunk_id"]

    ok, text = await phone_lines.check(trunk_id, "+914423456789")
    check("a registered line is reported connected", ok, text)
    check("and says a real call is the only full proof", "Send now" in text)

    sip.trunks.clear()
    ok, text = await phone_lines.check(trunk_id, "+914423456789")
    check("a line the call server forgot is reported", not ok)
    check("with how to reconnect it", "Press Save" in text, text)

    sip.fail_list = ConnectionRefusedError("refused")
    ok, text = await phone_lines.check(trunk_id, None)
    check("an unreachable call server is reported as such", not ok and "could not be reached" in text, text)


async def main():
    test_secrets_are_encrypted()
    test_public_view_hides_secrets()
    test_blank_secret_keeps_old()
    test_validation()
    test_resolution_order()
    test_unreadable_secret_never_falls_back()
    await test_email_sends_from_clinic()
    await test_whatsapp_sends_from_clinic()
    test_call_settings()
    test_engine_readiness_with_fakes()
    test_webhook_accepts_clinic_app()
    test_own_line_validation()
    await test_own_line_connects()
    await test_own_line_failures()
    await test_own_line_switched_off()
    await test_lines_never_removed()
    await test_own_line_check()
    phone_lines.use_api(None)

    failed = [r for r in RESULTS if not r[1]]
    print("\n" + "=" * 70)
    if failed:
        print("Failures:")
        for name, _ok, detail in failed:
            print(f"  - {name}: {detail}")
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    print("=" * 70)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
