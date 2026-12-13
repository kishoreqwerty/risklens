"""HTTP limits (Phase 7): request-body size and per-merchant rate limits.

Body size: an ASGI middleware that rejects a request with 413 before routing, authentication or any
database access. A declared Content-Length above the limit is refused without reading the body; any
other body (chunked or streamed) is read only up to the limit plus one chunk, then refused. Accepted
bodies are held in memory (at most the limit) and replayed to the application, so memory per request is
bounded by the limit.

Rate: a fixed-window counter per authenticated merchant, kept in PostgreSQL (`api_rate_limits`) so that
every API process and worker shares it. Each limited request runs one atomic upsert; the request that
takes the count past the limit, and every later one in the window, gets 429 with Retry-After (seconds
until the window ends). Rejected requests still count, which keeps a client that ignores Retry-After
limited. If the counter cannot be updated (database unavailable), the request fails with 503, like every
other limited route, all of which need PostgreSQL anyway.
"""

import json
import math
import time

from fastapi import HTTPException

from observability import metrics as obs


class BodySizeLimit:
    """Pure ASGI middleware (no BaseHTTPMiddleware) so it can stop reading the body early."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = next((v for k, v in scope["headers"] if k == b"content-length"), None)
        if declared is not None:
            try:
                too_large = int(declared) > self.max_bytes
            except ValueError:
                too_large = False  # the server rejects malformed framing; the streamed count still applies
            if too_large:
                await self.reject(send)
                return
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return  # the client went away before the body was complete; nothing was processed
            body = message.get("body", b"")
            size += len(body)
            if size > self.max_bytes:
                await self.reject(send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()  # later messages (e.g. http.disconnect) come from the client

        await self.app(scope, replay, send)

    async def reject(self, send):
        obs.HTTP_LIMITED.labels("body_too_large").inc()
        body = json.dumps({"detail": {"code": "REQUEST_TOO_LARGE",
                                      "message": f"Request body exceeds {self.max_bytes} bytes",
                                      "max_bytes": self.max_bytes}}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})


class RateLimiter:
    """Fixed-window per-merchant limit. `clock` returns Unix seconds; tests replace it for deterministic windows."""

    def __init__(self, settings, database, clock=time.time):
        self.limit = settings.rate_limit_requests
        self.window = settings.rate_limit_window_seconds
        self.database = database
        self.clock = clock

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def check(self, merchant_id: str) -> None:
        if not self.enabled:
            return
        now = self.clock()
        start = int(now // self.window) * self.window
        with self.database() as connection:
            count = connection.execute(
                "INSERT INTO api_rate_limits (merchant_id, window_seconds, window_start, requests) VALUES (%s,%s,%s,1) "
                "ON CONFLICT (merchant_id, window_seconds, window_start) "
                "DO UPDATE SET requests = api_rate_limits.requests + 1 RETURNING requests",
                (merchant_id, self.window, start)).fetchone()["requests"]
            if count == 1:  # first request of a new window: drop this merchant's finished windows
                connection.execute("DELETE FROM api_rate_limits WHERE merchant_id=%s AND window_start < %s",
                                   (merchant_id, start))
        if count > self.limit:
            retry_after = max(1, math.ceil(start + self.window - now))
            obs.HTTP_LIMITED.labels("rate_limited").inc()
            raise HTTPException(429, {"code": "RATE_LIMITED",
                                      "message": f"More than {self.limit} requests in {self.window} s for this merchant",
                                      "limit": self.limit, "window_seconds": self.window,
                                      "retry_after_seconds": retry_after},
                                headers={"Retry-After": str(retry_after)})
