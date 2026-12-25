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
from src.core import query_log
from src.core.query_log import QueryLogger, verify_log
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.replies import model_reply
from tests.test_company_sign_in import (  # noqa: F401  (the fixtures are used by name)
    UI, UNAVAILABLE, app, auth, begin, browser, clock, come_back, events, log, provider, redeem,
    ticket_of,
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


# --- failures without a line of their own are counted in "not_logged" ---


def total(log, reason):
    """How many failures the log tells of: one for each line, and those it only counts."""
    found = lines(log, reason)
    return len(found) + sum(event.get("not_logged", 0) for event in found)


def wait_for(check):
    end = time.monotonic() + 8
    while not check():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.05)


def counted(log, reason):
    return [event["not_logged"] for event in lines(log, reason) if "not_logged" in event]


@pytest.mark.parametrize("send, reason", FLOODS)
@pytest.mark.parametrize("failures", [1, MOST_LINES - 1, MOST_LINES, MOST_LINES + 1, FLOOD])
def test_the_log_tells_the_exact_number_of_failures(app, log, send, reason, failures):
    with browser(app) as client:
        for _ in range(failures):
            send(client)
    assert total(log, reason) == failures
    # A failure that has a line of its own is not counted a second time.
    assert counted(log, reason) == ([failures - MOST_LINES] if failures > MOST_LINES else [])


@pytest.mark.parametrize("send, reason", FLOODS)
def test_the_number_is_exact_when_many_threads_send_for_minutes(app, log, later, send, reason):
    with browser(app) as client:
        threads = [
            threading.Thread(target=lambda: [send(client) for _ in range(25)]) for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        # New minutes begin while the failures arrive.
        for _ in range(4):
            time.sleep(0.05)
            later(61)
        for thread in threads:
            thread.join()
    assert total(log, reason) == 200


def test_the_next_line_of_the_same_kind_carries_the_number(app, log, later, monkeypatch):
    # Without the regular check, so only the next failure can bring the number.
    monkeypatch.setattr("src.api.app.FLOOD_CHECK_SECONDS", 1000)
    with browser(app) as client:
        for _ in range(FLOOD):
            bad_ticket(client)
        later(61)
        bad_callback(client)
        last = bad_ticket(client)
    assert counted(log, "invalid_ticket") == [FLOOD - MOST_LINES + 1]
    carrier = lines(log, "invalid_ticket")[-1]
    assert carrier["request_id"] == last.headers["X-Request-ID"]
    assert counted(log, "invalid_cookie") == []
    assert total(log, "invalid_ticket") == FLOOD + 1


def test_the_number_is_written_when_a_flood_ends(app, log, later):
    with browser(app) as client:
        for _ in range(FLOOD):
            bad_ticket(client)
        # Longer than the time between two checks: the minute is not over yet.
        time.sleep(1.5)
        assert counted(log, "invalid_ticket") == []
        later(61)
        wait_for(lambda: counted(log, "invalid_ticket"))
        assert total(log, "invalid_ticket") == FLOOD
        last = lines(log, "invalid_ticket")[-1]
        # It belongs to no single request.
        assert (last["request_id"], last["user"], last["status"]) == (None, None, "failed")
    assert total(log, "invalid_ticket") == FLOOD


def test_the_number_is_written_once_when_the_service_stops(app, log):
    for _ in range(3):
        with browser(app) as client:
            if not log.exists() or not events(log):
                for _ in range(FLOOD):
                    bad_ticket(client)
                    bad_callback(client)
    for reason in ("invalid_ticket", "invalid_cookie"):
        assert counted(log, reason) == [FLOOD - MOST_LINES]
        assert total(log, reason) == FLOOD


def refuse_final_lines(monkeypatch):
    """Let the log refuse each line that belongs to no request. Returns the refusals."""
    real, refused = QueryLogger.record_sign_in, []

    def record(self, **event):
        if event["request_id"] is None:
            refused.append(event)
            raise RuntimeError("Query log unavailable")
        real(self, **event)

    monkeypatch.setattr(QueryLogger, "record_sign_in", record)
    return refused


def test_a_number_the_log_refuses_is_kept_for_the_next_line(app, log, later, monkeypatch):
    refused = refuse_final_lines(monkeypatch)
    with browser(app) as client:
        for _ in range(FLOOD):
            bad_ticket(client)
        later(61)
        # Tried more than once, and the service goes on.
        wait_for(lambda: len(refused) >= 2)
        assert bad_ticket(client).status_code == 401
    assert total(log, "invalid_ticket") == FLOOD + 1


def test_a_number_refused_at_the_stop_is_kept_and_the_service_stops(app, log, monkeypatch):
    with monkeypatch.context() as patch:
        refused = refuse_final_lines(patch)
        with browser(app) as client:
            for _ in range(FLOOD):
                bad_ticket(client)
            started = time.monotonic()
        assert time.monotonic() - started < 7
        assert len(refused) == 1
    with browser(app):
        pass
    assert total(log, "invalid_ticket") == FLOOD


def test_failures_while_the_disk_is_full_are_counted_too(app, log, monkeypatch):
    handler = query_log._QueryFileHandler
    with browser(app) as client:
        with monkeypatch.context() as patch:
            def full(_self, _record):
                raise OSError("no space")

            patch.setattr(handler, "emit", full)
            replies = [bad_ticket(client).status_code for _ in range(FLOOD)]
            wait_for(lambda: client.get("/health/ready").status_code == 503)
        assert set(replies) <= {401, 503}
        wait_for(lambda: client.get("/health/ready").status_code == 200)
    assert total(log, "invalid_ticket") == FLOOD


def test_the_service_stops_in_time_while_the_disk_is_full(app, monkeypatch):
    def full(_self, _record):
        raise OSError("no space")

    monkeypatch.setattr(query_log._QueryFileHandler, "emit", full)
    with browser(app) as client:
        for _ in range(FLOOD):
            bad_ticket(client)
        started = time.monotonic()
    assert time.monotonic() - started < 7


def test_verify_log_accepts_the_lines_with_a_number(app, log, later):
    with browser(app) as client:
        for _ in range(FLOOD):
            bad_ticket(client)
        later(61)
        wait_for(lambda: counted(log, "invalid_ticket"))
        for _ in range(FLOOD):
            bad_ticket(client)
    assert len(counted(log, "invalid_ticket")) == 2
    assert verify_log([log]) == (len(events(log)), None)


def test_other_sign_ins_carry_no_number(app, provider, log):
    provider.claims = {"groups": []}
    with browser(app) as client:
        for _ in range(FLOOD):
            bad_ticket(client)
        come_back(client, provider)
        provider.claims = {}
        redeem(client, ticket_of(come_back(client, provider)))
    others = [event for event in events(log) if event["user"] is not None]
    assert {event["status"] for event in others} == {"failed", "success"}
    assert all("not_logged" not in event for event in others)


# --- the company's provider cannot be reached ---


def start_in_an_outage(client, provider):
    provider.down = ("/.well-known/openid-configuration",)
    return client.get("/auth/oidc/start")


def return_in_an_outage(client, provider):
    provider.down = ("/token",)
    return come_back(client, provider)


OUTAGES = [
    pytest.param(start_in_an_outage, id="start"),
    pytest.param(return_in_an_outage, id="callback"),
]


def outages(log):
    return [event for event in events(log) if event["status"] == "unavailable"]


def outage_total(log):
    return len(outages(log)) + sum(event.get("not_logged", 0) for event in outages(log))


@pytest.mark.parametrize("send", OUTAGES)
@pytest.mark.parametrize("attempts", [1, MOST_LINES, MOST_LINES + 1, FLOOD])
def test_an_outage_writes_few_lines_and_the_exact_number(app, provider, log, send, attempts):
    with browser(app) as client:
        replies = [send(client, provider) for _ in range(attempts)]
    # The person sees the same message, whether the attempt got a line or not.
    assert {(reply.status_code, reply.headers["Location"]) for reply in replies} == {
        (303, UNAVAILABLE)
    }
    assert all(reply.headers["Cache-Control"] == "no-store" for reply in replies)
    assert len(outages(log)) == min(attempts, MOST_LINES)
    assert outage_total(log) == attempts
    assert len(events(log)) == len(outages(log))
    assert {(event["user"], event["method"], event["reason"]) for event in outages(log)} == {
        (None, "company", None)
    }


def test_both_steps_of_an_outage_share_one_count(app, provider, log):
    with browser(app) as client:
        # First, because the service remembers the provider's addresses once it has read them.
        for _ in range(FLOOD):
            start_in_an_outage(client, provider)
        for _ in range(FLOOD):
            return_in_an_outage(client, provider)
    assert len(outages(log)) == MOST_LINES
    assert outage_total(log) == 2 * FLOOD


def test_the_number_of_an_outage_is_written_when_its_minute_is_over(app, provider, log, later):
    with browser(app) as client:
        for _ in range(FLOOD):
            start_in_an_outage(client, provider)
        later(61)
        wait_for(lambda: any("not_logged" in event for event in outages(log)))
        last = outages(log)[-1]
        assert (last["request_id"], last["not_logged"]) == (None, FLOOD - MOST_LINES)
    assert outage_total(log) == FLOOD


def test_an_outage_and_a_flood_of_failures_do_not_hide_each_other(app, provider, log):
    with browser(app) as client:
        for _ in range(FLOOD):
            start_in_an_outage(client, provider)
        for _ in range(FLOOD + 1):
            bad_ticket(client)
    assert len(outages(log)) == len(lines(log, "invalid_ticket")) == MOST_LINES
    assert (outage_total(log), total(log, "invalid_ticket")) == (FLOOD, FLOOD + 1)


def test_an_outage_of_the_log_still_refuses_with_an_error(app, provider, monkeypatch):
    def refuse(_self, **_event):
        raise RuntimeError("Query log unavailable")

    with browser(app) as client:
        monkeypatch.setattr(QueryLogger, "record_sign_in", refuse)
        assert start_in_an_outage(client, provider).status_code == 503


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
