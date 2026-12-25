"""What people who are not signed in can use up: the audit log and open connections.

SEC-LIM-003: every bad ticket and every bad company callback writes a line to the audit log,
so anyone can fill the disk. A full disk stops the service for everybody.
SEC-LIM-004: a request whose body never ends is waited for without a time limit.

Everything goes through the HTTP addresses. The clock of the limits is moved by replacing
time.time, so the code must look it up when it is called.
"""

import asyncio
import json
import socket
import threading
import time
from collections import Counter

import pytest
import uvicorn

from src.api.app import create_app
from src.api.limits import Limits
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.replies import model_reply
from tests.test_company_sign_in import (  # noqa: F401  (the fixtures are used by name)
    UI, app, auth, begin, browser, clock, come_back, events, log, provider, redeem, ticket_of,
)

FLOOD = 100
# Lines that one kind of failure may add in a minute. The first must be there, so that an
# attack can be seen; a few more leave the code some freedom.
MOST_LINES = 5
BODY_SECONDS = "LIMIT_REQUEST_BODY_SECONDS"


# --- SEC-LIM-003: the audit log during a flood ---


def lines(log, reason):
    return [event for event in events(log) if event.get("reason") == reason]


@pytest.fixture
def later(monkeypatch):
    """Move the clock of the limits forward."""
    real, moved = time.time, [0]
    monkeypatch.setattr(time, "time", lambda: real() + moved[0])

    def move(seconds):
        moved[0] += seconds

    return move


def bad_ticket(client):
    return redeem(client, "not-a-ticket")


def bad_callback(client):
    return client.get("/auth/oidc/callback")


def refused_by_provider(client):
    return client.get("/auth/oidc/callback", params={"error": "access_denied"})


FLOODS = [
    pytest.param(bad_ticket, "invalid_ticket", id="tickets"),
    pytest.param(bad_callback, "invalid_cookie", id="callbacks"),
    pytest.param(refused_by_provider, "refused_by_provider", id="callbacks with an error"),
]


@pytest.mark.parametrize("send, reason", FLOODS)
def test_a_flood_of_bad_requests_does_not_fill_the_audit_log(app, log, send, reason):
    with browser(app) as client:
        replies = [send(client) for _ in range(FLOOD)]
    assert 1 <= len(lines(log, reason)) <= MOST_LINES
    # Refused as before, whatever the log does.
    assert all(
        reply.status_code in (401, 429)
        or reply.headers.get("Location", "").startswith(UI + "?error=")
        for reply in replies
    )


@pytest.mark.parametrize("send, reason", FLOODS)
def test_a_flood_from_many_threads_does_not_fill_the_audit_log(app, log, send, reason):
    with browser(app) as client:
        threads = [
            threading.Thread(target=lambda: [send(client) for _ in range(10)]) for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert 1 <= len(lines(log, reason)) <= MOST_LINES


@pytest.mark.parametrize("send, reason", FLOODS)
def test_a_flood_that_goes_on_is_logged_again_after_a_minute(app, log, later, send, reason):
    with browser(app) as client:
        for _ in range(FLOOD):
            send(client)
        first = len(lines(log, reason))
        later(61)
        for _ in range(FLOOD):
            send(client)
    both = len(lines(log, reason))
    # Otherwise the log would say that the attack ended long before it did.
    assert first < both <= 2 * MOST_LINES


def test_company_users_can_sign_in_during_a_flood_and_are_logged(app, provider, log):
    with browser(app) as client:
        for _ in range(FLOOD):
            bad_ticket(client)
            bad_callback(client)
        # No limit may refuse them because of requests that somebody else sent.
        signed_in = [redeem(client, ticket_of(come_back(client, provider))) for _ in range(10)]
    assert [reply.status_code for reply in signed_in] == [200] * 10
    seen = Counter(event["status"] for event in events(log))
    assert seen["success"] == 10
    assert seen["failed"] <= 2 * MOST_LINES


def test_a_flood_does_not_hide_the_refusal_of_a_known_user(app, provider, log):
    provider.claims = {"groups": []}
    with browser(app) as client:
        for _ in range(FLOOD):
            bad_callback(client)
        for number in range(MOST_LINES + 3):
            provider.claims = {"groups": [], "sub": f"user-{number}"}
            come_back(client, provider)
    # The company confirmed who these people are, so a flood cannot invent them.
    refused = [event["user"] for event in lines(log, "no_role")]
    assert refused == [f"oidc:user-{number}" for number in range(MOST_LINES + 3)]
    assert len(lines(log, "invalid_cookie")) <= MOST_LINES


def test_one_kind_of_flood_does_not_hide_another(app, log):
    with browser(app) as client:
        for _ in range(FLOOD):
            bad_ticket(client)
        bad_callback(client)
        refused_by_provider(client)
    assert len(lines(log, "invalid_ticket")) <= MOST_LINES
    assert len(lines(log, "invalid_cookie")) == len(lines(log, "refused_by_provider")) == 1


# --- SEC-LIM-004: a request body that never ends ---


class SlowModel:
    """Takes longer to answer than a body may take to arrive."""

    def generate(self, prompt):
        time.sleep(1.5)
        first = json.loads(prompt.split("<documents>\n", 1)[1].split("\n", 1)[0])
        return Completion(model_reply(first["id"]))


@pytest.fixture
def short(monkeypatch):
    monkeypatch.setenv(BODY_SECONDS, "1")


def service(auth, **settings):
    chunks = [Chunk("general/a.md#000", "general/a.md", "general", "holiday form")]
    return create_app(chunks=chunks, client_factory=SlowModel, auth=auth, **settings)


async def send_body(app, path, parts, method="POST"):
    """Send a request whose body arrives as these parts say. Returns the replies."""
    sent = []

    async def receive():
        async for part in parts:
            return {"type": "http.request", "body": part, "more_body": True}
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "method": method, "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "", "scheme": "https", "http_version": "1.1",
        "headers": [(b"content-type", b"application/json"), (b"content-length", b"1000")],
        "client": ("127.0.0.1", 1), "server": ("testserver", 443),
    }
    started = time.monotonic()
    async with asyncio.timeout(10):
        await app(scope, receive, send)
    return sent, time.monotonic() - started


async def one_byte_then_nothing():
    yield b"{"


async def one_byte_at_a_time():
    while True:
        await asyncio.sleep(0.1)
        yield b" "


@pytest.mark.parametrize("parts", [one_byte_then_nothing, one_byte_at_a_time])
@pytest.mark.parametrize("method, path", [
    ("POST", "/auth/login"), ("POST", "/auth/ticket"), ("POST", "/ask"), ("GET", "/health/live"),
])
def test_a_body_that_never_ends_is_refused_in_time(short, auth, log, method, path, parts):
    (start, body), seconds = asyncio.run(send_body(service(auth), path, parts(), method))
    assert start["status"] == 408
    assert json.loads(body["body"]) == {"detail": "request took too long"}
    # The rest of the body may still come, so this connection cannot be used again.
    assert (b"connection", b"close") in start["headers"]
    # The time is for the whole body: a byte now and then does not buy more of it.
    assert seconds >= 0.9
    # Nor may it fill the log instead.
    assert not log.exists() or not events(log)


def test_a_slow_answer_is_not_a_slow_body(short, auth):
    with browser(service(auth)) as client:
        token = client.post(
            "/auth/login", json={"username": "alice", "password": "test-password"}
        ).json()["token"]
        started = time.monotonic()
        reply = client.post(
            "/ask", json={"question": "holiday"}, headers={"Authorization": f"Bearer {token}"}
        )
    assert time.monotonic() - started > 1
    assert (reply.status_code, reply.json()["found"]) == (200, True)


def test_a_body_may_take_ten_seconds_by_default(monkeypatch):
    monkeypatch.delenv(BODY_SECONDS, raising=False)
    assert Limits.from_env().request_body_seconds == 10


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "soon", ""])
def test_a_wrong_time_for_the_body_stops_the_service(monkeypatch, auth, value):
    monkeypatch.setenv(BODY_SECONDS, value)
    with pytest.raises(ValueError, match=BODY_SECONDS):
        service(auth)


def test_a_real_server_closes_connections_with_half_a_body(short, auth):
    server = uvicorn.Server(uvicorn.Config(
        service(auth), host="127.0.0.1", port=0, log_level="critical", lifespan="on"
    ))
    # A daemon, so a server that never stops fails the test and does not block pytest.
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    held = []
    try:
        end = time.monotonic() + 30
        while not server.started and time.monotonic() < end:
            time.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        for _ in range(30):
            connection = socket.create_connection(("127.0.0.1", port), timeout=10)
            held.append(connection)
            connection.sendall(
                b"POST /ask HTTP/1.1\r\nHost: test\r\nContent-Length: 1000\r\n\r\n{"
            )
        for connection in held:
            reply = b""
            # An empty read means that the server closed the connection.
            while part := connection.recv(4096):
                reply += part
            assert reply.startswith(b"HTTP/1.1 408 ")
    finally:
        for connection in held:
            connection.close()
        server.should_exit = True
        thread.join(10)
