"""
Register the carrier's outbound trunk with LiveKit. Run once.

The problem this solves: the day the phone numbers arrive, nobody should have
to write code. The carrier hands over four values — an address, a username, a
password and a number — and LiveKit needs them registered as a trunk before it
can dial anything. That registration returns an id, and the id is the only
telephony setting the running engine reads.

    python -m scripts.provision_sip_trunk

Reads SIP_TRUNK_ADDRESS, SIP_TRUNK_USERNAME, SIP_TRUNK_PASSWORD,
SIP_TRUNK_TRANSPORT and SIP_FROM_NUMBER from .env, creates the trunk, and
prints the id to paste into SIP_OUTBOUND_TRUNK_ID.

    --list      show the trunks already registered and exit
    --name      a label for this trunk (default: the carrier's host)

Safe to re-read, not safe to re-run blindly: a second run creates a second
trunk pointing at the same carrier, which works but makes the list confusing.
It checks for an existing trunk with the same address first and refuses unless
--force is given.
"""

import argparse
import asyncio
import sys

from livekit import api

from app.config import get_settings
from app.services.channels.voice import _http_url

_TRANSPORTS = {
    "udp": api.SIP_TRANSPORT_UDP,
    "tcp": api.SIP_TRANSPORT_TCP,
    "tls": api.SIP_TRANSPORT_TLS,
    "auto": api.SIP_TRANSPORT_AUTO,
}


def _client(settings):
    return api.LiveKitAPI(
        url=_http_url(settings.LIVEKIT_URL),
        api_key=settings.LIVEKIT_API_KEY,
        api_secret=settings.LIVEKIT_API_SECRET,
    )


async def list_trunks() -> int:
    settings = get_settings()
    lkapi = _client(settings)
    try:
        response = await lkapi.sip.list_sip_outbound_trunk(
            api.ListSIPOutboundTrunkRequest()
        )
    finally:
        await lkapi.aclose()

    trunks = list(response.items)
    if not trunks:
        print("No outbound trunks registered on this LiveKit server.")
        return 0

    print(f"{len(trunks)} outbound trunk(s):\n")
    for trunk in trunks:
        print(f"  id       {trunk.sip_trunk_id}")
        print(f"  name     {trunk.name}")
        print(f"  address  {trunk.address}")
        print(f"  numbers  {', '.join(trunk.numbers) or '(none)'}")
        print()
    return 0


async def create_trunk(name: str | None, force: bool) -> int:
    settings = get_settings()

    missing = [
        key
        for key, value in (
            ("SIP_TRUNK_ADDRESS", settings.SIP_TRUNK_ADDRESS),
            ("SIP_TRUNK_USERNAME", settings.SIP_TRUNK_USERNAME),
            ("SIP_TRUNK_PASSWORD", settings.SIP_TRUNK_PASSWORD),
            ("SIP_FROM_NUMBER", settings.SIP_FROM_NUMBER),
        )
        if not value
    ]
    if missing:
        print("Cannot register a trunk — these are not set in .env:\n")
        for key in missing:
            print(f"  {key}")
        print(
            "\nThese four values come from the carrier (VoiceLink: the SIP "
            "credentials page). Fill them in, then run this again."
        )
        return 1

    transport_name = (settings.SIP_TRUNK_TRANSPORT or "udp").lower()
    transport = _TRANSPORTS.get(transport_name)
    if transport is None:
        print(
            f"SIP_TRUNK_TRANSPORT={transport_name!r} is not one of "
            f"{', '.join(_TRANSPORTS)}."
        )
        return 1

    lkapi = _client(settings)
    try:
        existing = await lkapi.sip.list_sip_outbound_trunk(
            api.ListSIPOutboundTrunkRequest()
        )
        clash = [
            t for t in existing.items if t.address == settings.SIP_TRUNK_ADDRESS
        ]
        if clash and not force:
            print(
                f"A trunk for {settings.SIP_TRUNK_ADDRESS} already exists:\n\n"
                f"  SIP_OUTBOUND_TRUNK_ID={clash[0].sip_trunk_id}\n\n"
                "Paste that into .env. Pass --force to register a second one "
                "anyway."
            )
            return 1

        trunk = await lkapi.sip.create_sip_outbound_trunk(
            api.CreateSIPOutboundTrunkRequest(
                trunk=api.SIPOutboundTrunkInfo(
                    name=name or f"carrier {settings.SIP_TRUNK_ADDRESS}",
                    address=settings.SIP_TRUNK_ADDRESS,
                    transport=transport,
                    numbers=[settings.SIP_FROM_NUMBER],
                    auth_username=settings.SIP_TRUNK_USERNAME,
                    auth_password=settings.SIP_TRUNK_PASSWORD,
                )
            )
        )
    except Exception as exc:
        print(f"LiveKit refused the trunk: {type(exc).__name__}: {exc}")
        print(
            "\nUsual causes, in order of likelihood:\n"
            "  - the SIP service is not running (docker compose ps livekit-sip)\n"
            "  - LIVEKIT_URL / keys point at a different server than you think\n"
            "  - the carrier's address needs a port, e.g. sip.example.com:5060"
        )
        return 1
    finally:
        await lkapi.aclose()

    print("Trunk registered.\n")
    print("Put this line in .env (comment the old one out, do not delete it):\n")
    print(f"  SIP_OUTBOUND_TRUNK_ID={trunk.sip_trunk_id}\n")
    print(
        "Then restart the scheduler and the reminder worker. The call rung on "
        "every existing reminder starts working at that moment — no reminder "
        "needs editing."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--list", action="store_true", help="list registered trunks and exit"
    )
    parser.add_argument("--name", default=None, help="label for the new trunk")
    parser.add_argument(
        "--force",
        action="store_true",
        help="register even if a trunk for this address already exists",
    )
    args = parser.parse_args()

    if args.list:
        return asyncio.run(list_trunks())
    return asyncio.run(create_trunk(args.name, args.force))


if __name__ == "__main__":
    sys.exit(main())
