"""
Test safety guard. Import this FIRST in every automated test script.

The problem it solves
---------------------
A test meant to check "WhatsApp is switched off" sent a real request to Meta.
It "switched off" WhatsApp by removing two environment variables, but the app
also reads the real `.env` file, which still held the live access token. So
the test ran with production credentials and a real network connection, and
nothing stopped it. If the recipient had been on Meta's allowed list, a real
person would have received a message from a test run.

What this module does, before any `app.*` import
------------------------------------------------
1. Points settings at `.env.test` (throwaway values, no secrets) instead of
   `.env`, and stops `load_dotenv()` elsewhere in the app from pulling the real
   `.env` into the environment.
2. Removes any app setting already present in the shell environment, so a
   token exported in someone's terminal cannot leak in either.
3. Refuses every network connection that is not to this machine. A test that
   forgets its fake client now fails loudly instead of reaching Meta, an LLM,
   an SMTP server or LiveKit.
4. Refuses to run database tests against any database whose name does not end
   in `_test`, because those tests delete rows.

Live smoke scripts that are meant to reach real services do not import this.
They are skipped unless ALLOW_LIVE_CALLS=1 is set by hand.
"""

import ipaddress
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

_HERE = Path(__file__).resolve().parent
_ENV_TEST = _HERE / ".env.test"

if "app.config" in sys.modules:
    # Settings may already be cached with real values. Too late to be safe.
    raise RuntimeError("testenv must be imported before any app module.")


# ---------------------------------------------------------------- settings


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


if not _ENV_TEST.exists():
    raise RuntimeError(f"{_ENV_TEST} is missing; tests will not run on the real .env.")

_TEST_VALUES = _read_env_file(_ENV_TEST)

# Settings (app/config.py) reads APP_ENV_FILE to decide which file to load.
os.environ["APP_ENV_FILE"] = str(_ENV_TEST)

# Two app modules call load_dotenv() at import time, which would copy the real
# .env into os.environ. Replace it before they import it.
import dotenv  # noqa: E402
import dotenv.main  # noqa: E402


def _test_load_dotenv(*_args, **_kwargs) -> bool:
    return True


dotenv.load_dotenv = _test_load_dotenv
dotenv.main.load_dotenv = _test_load_dotenv

# Strip every app setting inherited from the shell, then apply test values.
from app.config import Settings  # noqa: E402  (imports nothing heavy)

for _name in Settings.model_fields:
    if _name not in _TEST_VALUES:
        os.environ.pop(_name, None)
        os.environ.pop(_name.lower(), None)
for _name, _value in _TEST_VALUES.items():
    os.environ[_name] = _value

# Uploaded files. Without this the default, storage/sales_media, is the
# developer's own upload folder inside the repo, and every test run left its
# photos and PDFs there next to the real ones. Each run gets a throwaway folder
# outside the repo instead, removed when the run ends.
if "SALES_MEDIA_DIR" not in _TEST_VALUES:
    import atexit  # noqa: E402
    import shutil  # noqa: E402
    import tempfile  # noqa: E402

    _MEDIA_DIR = tempfile.mkdtemp(prefix="sales_media_test_")
    os.environ["SALES_MEDIA_DIR"] = _MEDIA_DIR
    atexit.register(shutil.rmtree, _MEDIA_DIR, ignore_errors=True)


# ---------------------------------------------------------------- network


class ExternalNetworkBlocked(ConnectionRefusedError):
    """A test tried to reach something other than this machine."""


def _is_local_host(host) -> bool:
    if host is None:
        return False
    if isinstance(host, (bytes, bytearray)):  # httpx passes hostnames as bytes
        host = host.decode("ascii", "replace")
    host = str(host).strip("[]")
    if host in ("localhost", "testserver") or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


_real_getaddrinfo = socket.getaddrinfo
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _guarded_getaddrinfo(host, *args, **kwargs):
    if host is not None and not _is_local_host(host):
        if isinstance(host, (bytes, bytearray)):
            host = host.decode("ascii", "replace")
        raise ExternalNetworkBlocked(
            f"Test tried to reach '{host}'. Tests may only connect to this "
            "machine. Use a fake client instead."
        )
    return _real_getaddrinfo(host, *args, **kwargs)


def _check_address(address) -> None:
    if isinstance(address, tuple) and address and not _is_local_host(address[0]):
        raise ExternalNetworkBlocked(
            f"Test tried to connect to {address[0]}. Tests may only connect "
            "to this machine."
        )


def _guarded_connect(self, address):
    _check_address(address)
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    _check_address(address)
    return _real_connect_ex(self, address)


socket.getaddrinfo = _guarded_getaddrinfo
socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex

# asyncio on Windows connects through the proactor, which never calls
# socket.connect, and a numeric IP skips getaddrinfo. Guard that path too.
import asyncio.proactor_events  # noqa: E402
import asyncio.selector_events  # noqa: E402


def _guard_loop_connect(loop_class) -> None:
    original = loop_class.sock_connect

    async def sock_connect(self, sock, address):
        _check_address(address)
        return await original(self, sock, address)

    loop_class.sock_connect = sock_connect


_guard_loop_connect(asyncio.proactor_events.BaseProactorEventLoop)
_guard_loop_connect(asyncio.selector_events.BaseSelectorEventLoop)


# ---------------------------------------------------------------- database


def _check_database() -> None:
    url = os.environ.get("DATABASE_URL", "")
    parsed = urlparse(url.replace("+asyncpg", ""))
    name = (parsed.path or "").lstrip("/")
    if not name.endswith("_test"):
        raise RuntimeError(
            f"DATABASE_URL names '{name}'. Tests delete rows, so they only run "
            "against a database whose name ends in _test."
        )
    if not _is_local_host(parsed.hostname):
        raise RuntimeError("The test database must be on this machine.")


_check_database()

# A Windows console may not know every character a test or a traceback prints.
# Show a "?" there; do not turn a printed line into a failed test.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(errors="replace")
