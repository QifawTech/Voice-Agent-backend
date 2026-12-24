"""
Voice Agent Platform: a limit on how big a request may be.

The problem: the WhatsApp webhook is open to the internet, and it has to read
the whole request before it can check the signature. Without a limit, anybody
could send it a 2 GB "message" and fill the server's memory before the first
check runs. A 2 GB "photo" upload would fill the disk the same way.

So requests are cut off while they arrive: by the size they announce, and by
the size they really turn out to be, because the announcement can lie.

    the WhatsApp webhook   4 MB   (Meta's own limit for one delivery is 3 MB)
    everything else       25 MB   (a sales photo or PDF may be 20 MB)

This is written as plain ASGI (the low-level interface under FastAPI) because
it must see each piece of the request as it comes in, before anything stores it.
"""

from __future__ import annotations

import json

MB = 1024 * 1024
WEBHOOK_PREFIX = "/api/v1/webhooks/"
WEBHOOK_MAX_BYTES = 4 * MB
DEFAULT_MAX_BYTES = 25 * MB


class _TooLarge(Exception):
    pass


def limit_for(path: str) -> int:
    return WEBHOOK_MAX_BYTES if path.startswith(WEBHOOK_PREFIX) else DEFAULT_MAX_BYTES


class BodyLimitMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = limit_for(scope.get("path", ""))
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                try:
                    announced = int(value)
                except ValueError:
                    announced = 0
                if announced > limit:
                    return await self._refuse(send, limit)

        seen = 0
        started = False

        async def counted():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body") or b"")
                if seen > limit:
                    raise _TooLarge()
            return message

        async def watched(message):
            nonlocal started
            if message["type"] == "http.response.start":
                if seen > limit:
                    # Something below turned our refusal into its own error
                    # page. Say what really happened.
                    raise _TooLarge()
                started = True
            await send(message)

        try:
            await self.app(scope, counted, watched)
        except _TooLarge:
            if not started:
                await self._refuse(send, limit)

    @staticmethod
    async def _refuse(send, limit: int) -> None:
        body = json.dumps({"detail": f"The request is larger than {limit // MB} MB."}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()), (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})
