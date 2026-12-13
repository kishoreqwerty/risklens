"""HTTP limits (Phase 7): request-body size (413) and per-merchant rate limits (429), against real PostgreSQL.

Small limits keep the tests fast: 1,024-byte bodies and 5 requests per 10 s window. The rate limiter's clock
is replaced with a fixed value, so window boundaries and Retry-After are deterministic.
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.database import connect, migrate
from app.main import create_app
from app.settings import Settings

pytestmark = pytest.mark.integration

BODY_LIMIT, LIMIT, WINDOW, T0 = 1024, 5, 10, 1_000.0
TABLES = ("outbox_events", "audit_records", "transactions")


@pytest.fixture
def limits():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests")
    suffix = uuid4().hex[:10]
    merchants = [f"limit-a-{suffix}", f"limit-b-{suffix}"]
    keys = {m: uuid4().hex for m in merchants}
    settings = Settings(database_url=url, merchant_api_keys=keys, _env_file=None, max_request_body_bytes=BODY_LIMIT,
                        rate_limit_requests=LIMIT, rate_limit_window_seconds=WINDOW)
    migrate(settings)
    clock = {"now": T0}
    clients = []

    def make(**overrides):
        client = TestClient(create_app(settings.model_copy(update=overrides)))
        client.__enter__()
        client.app.state.rate_limiter.clock = lambda: clock["now"]
        clients.append(client)
        return client

    def headers(tenant=0, **extra):
        return {"X-API-Key": keys[merchants[tenant]], **extra}

    def count(table, tenant=0):
        with connect(settings) as connection:
            return connection.execute(f"SELECT count(*) AS n FROM {table} WHERE merchant_id=%s",
                                      (merchants[tenant],)).fetchone()["n"]

    def windows(tenant=0):
        with connect(settings) as connection:
            return [dict(r) for r in connection.execute(
                "SELECT window_start, requests FROM api_rate_limits WHERE merchant_id=%s ORDER BY window_start",
                (merchants[tenant],)).fetchall()]

    from types import SimpleNamespace
    yield SimpleNamespace(make=make, headers=headers, count=count, windows=windows, clock=clock, merchants=merchants,
                          settings=settings)
    for client in clients:
        client.__exit__(None, None, None)
    with connect(settings) as connection:
        for table in (*TABLES, "api_rate_limits"):
            connection.execute(f"DELETE FROM {table} WHERE merchant_id = ANY(%s)", (merchants,))


def transaction():
    return {"external_id": uuid4().hex, "account_id": "acct-limits", "amount_minor": 2500, "currency": "USD",
            "merchant_category": "retail", "occurred_at": datetime.now(UTC).isoformat()}


def padded(payload: dict, size: int) -> bytes:
    """Valid JSON of exactly `size` bytes (trailing whitespace is allowed after a JSON value)."""
    body = json.dumps(payload).encode()
    assert len(body) <= size
    return body + b" " * (size - len(body))


def post_raw(client, body, headers):
    return client.post("/v1/transactions", content=body, headers={**headers, "Content-Type": "application/json"})


# ---- Request-body size ---------------------------------------------------------------------------------

def test_body_exactly_at_the_limit_is_accepted_and_one_byte_over_is_413_without_writes(limits):
    client = limits.make()
    at_limit = padded(transaction(), BODY_LIMIT)
    accepted = post_raw(client, at_limit, limits.headers(**{"Idempotency-Key": uuid4().hex}))
    assert len(at_limit) == BODY_LIMIT and accepted.status_code == 201, accepted.text

    over = padded(transaction(), BODY_LIMIT + 1)
    refused = post_raw(client, over, limits.headers(**{"Idempotency-Key": uuid4().hex}))
    assert refused.status_code == 413
    assert refused.json() == {"detail": {"code": "REQUEST_TOO_LARGE",
                                         "message": f"Request body exceeds {BODY_LIMIT} bytes", "max_bytes": BODY_LIMIT}}
    assert [limits.count(t) for t in TABLES] == [1, 1, 1]  # only the accepted transaction
    # Refused before authentication and the rate limiter: only the accepted request was counted.
    assert limits.windows() == [{"window_start": 1000, "requests": 1}]


def test_streamed_oversized_body_is_413_without_writes(limits):
    # Through the test client (which buffers the body itself before calling the app): status and no writes.
    # How much the server reads is checked below, with the middleware alone and with a real server.
    client = limits.make()
    chunks = (b" " * 256 for _ in range(400))  # no Content-Length: httpx sends a generator body chunked
    refused = post_raw(client, chunks, limits.headers(**{"Idempotency-Key": uuid4().hex}))
    assert refused.status_code == 413 and refused.json()["detail"]["code"] == "REQUEST_TOO_LARGE"
    assert [limits.count(t) for t in TABLES] == [0, 0, 0] and limits.windows() == []


def test_middleware_stops_reading_a_stream_at_the_first_chunk_past_the_limit():
    import asyncio

    from app.limits import BodySizeLimit

    pulled, sent = [], []

    async def app(scope, receive, send):
        raise AssertionError("application called")

    async def receive():  # an endless stream of 256-byte chunks
        pulled.append(256)
        return {"type": "http.request", "body": b" " * 256, "more_body": True}

    async def send(message):
        sent.append(message)

    asyncio.run(BodySizeLimit(app, 1024)(
        {"type": "http", "headers": [(b"transfer-encoding", b"chunked")]}, receive, send))
    assert sum(pulled) == 1280 and sent[0]["status"] == 413  # 5 x 256: the fifth chunk crossed 1,024


def test_real_server_refuses_an_unfinished_chunked_body_without_waiting_for_it(limits):
    # uvicorn on a real socket. The client sends 1,280 bytes of a chunked body and never sends the final chunk;
    # the server must still answer 413, so it never waits for (or buffers) the rest of the stream.
    import socket
    import threading
    import time

    import uvicorn

    app = create_app(limits.settings)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            # Headers and 5 x 256 = 1,280 bytes of chunks (past the 1,024 limit) in one write, and no final
            # zero-length chunk: the body is never complete. Nothing more is sent, so the close is clean.
            conn.sendall(b"POST /v1/transactions HTTP/1.1\r\nHost: test\r\nContent-Type: application/json\r\n"
                         b"Transfer-Encoding: chunked\r\nIdempotency-Key: streamed\r\n"
                         b"X-API-Key: " + limits.headers()["X-API-Key"].encode() + b"\r\n\r\n"
                         + (b"100\r\n" + b" " * 256 + b"\r\n") * 5)
            reply = b""
            while chunk := conn.recv(4096):  # until the server closes (it sends Connection: close)
                reply += chunk
        assert reply.startswith(b"HTTP/1.1 413"), reply[:80]
        assert b"REQUEST_TOO_LARGE" in reply
        assert [limits.count(t) for t in TABLES] == [0, 0, 0]
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_streamed_body_within_the_limit_is_accepted(limits):
    client = limits.make()
    body = padded(transaction(), BODY_LIMIT)
    streamed = post_raw(client, (body[i:i + 100] for i in range(0, len(body), 100)),
                        limits.headers(**{"Idempotency-Key": uuid4().hex}))
    assert streamed.status_code == 201, streamed.text
    assert [limits.count(t) for t in TABLES] == [1, 1, 1]


def test_declared_content_length_over_the_limit_is_refused_before_the_body_is_read():
    # Unit-level: the middleware answers from the header alone and never calls receive().
    import asyncio

    from app.limits import BodySizeLimit

    sent, received = [], []

    async def app(scope, receive, send):  # must not be reached
        raise AssertionError("application called")

    async def receive():
        received.append(1)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "headers": [(b"content-length", b"1025")]}
    asyncio.run(BodySizeLimit(app, 1024)(scope, receive, send))
    assert received == [] and sent[0]["status"] == 413 and (b"connection", b"close") in sent[0]["headers"]


# ---- Per-merchant rate limit -----------------------------------------------------------------------------

def read_cases(client, headers):
    return client.get("/v1/cases", headers=headers, params={"limit": 1})


def test_concurrent_requests_from_one_merchant_admit_exactly_the_limit(limits):
    client = limits.make()
    with ThreadPoolExecutor(12) as pool:
        responses = list(pool.map(lambda _: read_cases(client, limits.headers()), range(12)))
    codes = sorted(r.status_code for r in responses)
    assert codes == [200] * LIMIT + [429] * (12 - LIMIT)
    limited = [r for r in responses if r.status_code == 429]
    assert all(r.headers["Retry-After"] == "10" for r in limited)  # window 1000-1010, clock at 1000
    assert limited[0].json()["detail"] == {"code": "RATE_LIMITED", "message": "More than 5 requests in 10 s for this merchant",
                                           "limit": LIMIT, "window_seconds": WINDOW, "retry_after_seconds": 10}
    assert limits.windows() == [{"window_start": 1000, "requests": 12}]  # every attempt counted once


def test_merchant_b_succeeds_while_merchant_a_is_limited_and_a_recovers_in_the_next_window(limits):
    client = limits.make()
    for _ in range(LIMIT):
        assert read_cases(client, limits.headers(0)).status_code == 200
    limits.clock["now"] = T0 + 3.4
    blocked = read_cases(client, limits.headers(0))
    assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "7"  # ceil(1010 - 1003.4)
    assert read_cases(client, limits.headers(1)).status_code == 200  # another merchant is not affected

    limits.clock["now"] = T0 + WINDOW  # next window
    assert read_cases(client, limits.headers(0)).status_code == 200
    assert limits.windows(0) == [{"window_start": 1010, "requests": 1}]  # the finished window was removed


def test_rate_limited_transaction_writes_nothing_and_idempotency_still_holds(limits):
    client = limits.make()
    for _ in range(LIMIT):
        assert read_cases(client, limits.headers()).status_code == 200
    body = transaction()
    key = {"Idempotency-Key": "limited-then-retried"}
    refused = client.post("/v1/transactions", json=body, headers=limits.headers(**key))
    assert refused.status_code == 429 and "Retry-After" in refused.headers
    assert [limits.count(t) for t in TABLES] == [0, 0, 0]

    limits.clock["now"] = T0 + WINDOW
    first = client.post("/v1/transactions", json=body, headers=limits.headers(**key))
    replay = client.post("/v1/transactions", json=body, headers=limits.headers(**key))
    assert first.status_code == 201 and replay.status_code == 200 and replay.json() == first.json()
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert [limits.count(t) for t in TABLES] == [1, 1, 1]


def test_the_limit_is_shared_across_api_processes(limits):
    # Two app instances (as two workers or containers would be) count in the same PostgreSQL table.
    one, two = limits.make(), limits.make()
    assert [read_cases(c, limits.headers()).status_code for c in (one, two, one, two, one)] == [200] * LIMIT
    assert read_cases(two, limits.headers()).status_code == 429
    assert read_cases(one, limits.headers()).status_code == 429


def test_unauthenticated_requests_are_not_counted(limits):
    client = limits.make()
    for _ in range(LIMIT + 2):
        assert read_cases(client, {"X-API-Key": "wrong-key-" + "x" * 20}).status_code == 401
    assert limits.windows() == [] and read_cases(client, limits.headers()).status_code == 200


def test_zero_disables_the_limit_and_writes_no_counter(limits):
    client = limits.make(rate_limit_requests=0)
    assert all(read_cases(client, limits.headers()).status_code == 200 for _ in range(LIMIT + 3))
    assert limits.windows() == []


def test_counter_unavailable_fails_closed_with_503_and_no_writes(limits, pooled_connections):
    client = limits.make()

    class CounterDown(pooled_connections.Proxy):
        def execute(self, query, *args, **kwargs):
            if "api_rate_limits" in query:
                raise psycopg.OperationalError("simulated: counter unavailable")
            return self.connection.execute(query, *args, **kwargs)

    pooled_connections.route(client, CounterDown)
    response = client.post("/v1/transactions", json=transaction(), headers=limits.headers(**{"Idempotency-Key": "k"}))
    assert response.status_code == 503
    assert [limits.count(t) for t in TABLES] == [0, 0, 0]
