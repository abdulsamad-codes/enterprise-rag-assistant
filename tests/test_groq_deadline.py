"""The provider call against a real HTTP server on this machine (NFR-01).

The real groq SDK is used, so these tests see its retries, its waits and its sockets.
The server chooses how to misbehave from the prompt text. No key and no internet needed.
"""

import asyncio
import gc
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
from functools import partial
from pathlib import Path

import pytest

from src.generation import groq_client, provider_client
from src.generation.groq_client import GroqClient
from src.generation.provider import ProviderError, ProviderTimeout
from src.generation.provider_client import LATENCY_BUDGET

KEY = "gsk-test-key-not-real"
ROOT = Path(__file__).resolve().parents[1]


def _http(status, body, *headers):
    head = [f"HTTP/1.1 {status}", "Content-Type: application/json", f"Content-Length: {len(body)}"]
    return "\r\n".join([*head, *headers, "", ""]).encode() + body


def _reply(text):
    return json.dumps({
        "id": "1", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    }).encode()


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            while self._one_request():
                pass
        except OSError:
            pass
        self.server.closed.set()

    def _one_request(self):
        length = 0
        if not self.rfile.readline():
            return False
        while (line := self.rfile.readline()) not in (b"\r\n", b""):
            name, _, value = line.decode().partition(":")
            if name.lower() == "content-length":
                length = int(value)
        prompt = json.loads(self.rfile.read(length))["messages"][0]["content"]
        with self.server.lock:
            self.server.prompts.append(prompt)
            earlier = self.server.prompts.count(prompt) - 1
        kind, _, detail = prompt.partition(":")
        if kind == "retry-after":
            self.wfile.write(_http("429 Too Many Requests", b"{}", f"Retry-After: {detail}"))
        elif kind == "fail-once" and not earlier:
            self.wfile.write(_http("503 Service Unavailable", b"{}", "Retry-After: 0.1"))
        elif kind == "reject":
            body = json.dumps({"error": {"message": f"Invalid API key {KEY}"}}).encode()
            self.wfile.write(_http("401 Unauthorized", body))
        elif kind == "stall":
            # Say nothing. This returns when the client closes the connection.
            return bool(self.rfile.read(1))
        elif kind == "trickle-headers":
            self.wfile.write(b"HTTP/1.1 200 OK\r\n")
            self._trickle(b"X-Slow: 1\r\n")
        elif kind == "trickle-body":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            self._trickle(b" ")
        else:
            self.wfile.write(_http("200 OK", _reply(f"reply to {prompt}")))
        return True

    def _trickle(self, piece):
        # Each piece arrives well inside the timeout for one read, so only a limit on
        # the whole call can end this. Writing fails once the client has gone.
        while True:
            self.wfile.write(piece)
            time.sleep(0.1)


@pytest.fixture
def server(monkeypatch):
    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
        request_queue_size = 128

    with Server(("127.0.0.1", 0), _Handler) as running:
        running.lock = threading.Lock()
        running.prompts = []
        running.closed = threading.Event()
        threading.Thread(target=running.serve_forever, args=(0.05,), daemon=True).start()
        # Makes a client that talks to this server.
        running.client = partial(
            GroqClient, api_key=KEY, base_url=f"http://127.0.0.1:{running.server_address[1]}"
        )
        # A proxy configured on the machine must not receive these requests.
        monkeypatch.setenv("NO_PROXY", "*")
        yield running
        running.shutdown()


def _run_together(jobs):
    """Start every job at the same moment; return each result or error, and its seconds."""
    ready, results = threading.Barrier(len(jobs)), [None] * len(jobs)

    def run(position, job):
        ready.wait()
        started = time.monotonic()
        try:
            outcome = job()
        except Exception as error:
            outcome = error
        results[position] = (outcome, time.monotonic() - started)

    threads = [threading.Thread(target=run, args=item) for item in enumerate(jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def _wait_until(condition, seconds=30):
    # Returns as soon as the condition is true, so a long wait only slows down a failure.
    limit = time.monotonic() + seconds
    while not condition() and time.monotonic() < limit:
        time.sleep(0.02)
    return condition()


def _abandon_only_after(monkeypatch, happened):
    """Give calls a short limit, but let none be abandoned before happened() is true.

    The first call in a program does slow work before it reaches the network. On a busy
    computer that alone can use up the limit, and the test would not test anything.
    """
    begin = asyncio.run_coroutine_threadsafe

    def begin_and_wait(request, loop):
        call = begin(request, loop)
        # Closing an old client also comes through here, and must not be held up.
        if request.__name__ != "close":
            assert _wait_until(happened, 60), "the call never got as far as the test needs"
        return call

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", begin_and_wait)
    monkeypatch.setattr(provider_client, "LATENCY_BUDGET", 1.0)


def test_every_slow_provider_ends_within_the_real_budget(server):
    # The one test at the full 8 seconds. The cases share a client and run together, so
    # it also shows that one stuck call does not hold up another.
    client = server.client()
    slow = ["retry-after:9", "stall", "trickle-headers", "trickle-body"]

    results = _run_together([lambda p=p: client.generate(p) for p in [*slow, "quick"]])

    assert LATENCY_BUDGET == 8.0
    for prompt, (outcome, seconds) in zip(slow, results):
        assert isinstance(outcome, ProviderTimeout), (prompt, outcome)
        assert seconds <= LATENCY_BUDGET, (prompt, seconds)
    quick, seconds = results[-1]
    assert quick.text == "reply to quick"
    assert seconds < 4


def test_overriding_timeout_and_retries_cannot_extend_the_budget(server, monkeypatch):
    monkeypatch.setattr(provider_client, "LATENCY_BUDGET", 1.0)
    client = server.client(timeout=60, max_retries=10)

    [(outcome, seconds)] = _run_together([lambda: client.generate("stall")])

    assert isinstance(outcome, ProviderTimeout)
    assert seconds <= 1.0
    assert client.worst_case_seconds == 1.0


def test_an_abandoned_call_closes_its_connection(server, monkeypatch):
    _abandon_only_after(monkeypatch, lambda: server.prompts)

    client = server.client()
    with pytest.raises(ProviderTimeout):
        client.generate("trickle-body")

    # The client object is still alive here, so it is the cancellation that closed it.
    assert server.closed.wait(30)


def test_an_abandoned_call_sends_nothing_more(server, monkeypatch):
    # A retry after the caller has gone would be paid for and read by nobody.
    _abandon_only_after(monkeypatch, lambda: server.prompts)

    client = server.client()
    with pytest.raises(ProviderTimeout):
        client.generate("retry-after:60")

    # The retry would come after a minute. Nothing is left on the loop that could send it.
    assert _wait_until(lambda: not asyncio.all_tasks(provider_client._loop))
    assert server.prompts == ["retry-after:60"]


def test_abandoned_calls_leave_no_threads_behind(server, monkeypatch):
    # A client for each call, as the command line makes them, so no client hides a thread.
    server.client().generate("warm up")
    ours = lambda: [t for t in threading.enumerate() if t.name.startswith("provider-")]
    before = len(ours())
    _abandon_only_after(monkeypatch, lambda: server.prompts.count("stall") == 20)

    # A long SDK timeout, so the first call is still waiting when the last one arrives.
    results = _run_together(
        [lambda: server.client(timeout=60).generate("stall")] * 20
    )

    assert all(isinstance(outcome, ProviderTimeout) for outcome, _ in results)
    assert before == 1
    assert _wait_until(lambda: len(ours()) == before)


def test_stuck_name_lookups_are_limited_and_still_end_on_time(monkeypatch):
    # The operating system's lookup cannot be cancelled, so its threads need a limit.
    release, attempts = threading.Event(), []

    class Slots(threading.BoundedSemaphore):
        def acquire(self, *args, **kwargs):
            attempts.append(1)
            return super().acquire(*args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: release.wait(60) and [])
    monkeypatch.setattr(provider_client, "_lookup_slots", Slots(3))
    monkeypatch.setenv("NO_PROXY", "*")
    _abandon_only_after(monkeypatch, lambda: len(attempts) == 8)
    # No retries, so eight attempts are eight calls. The SDK's own timeout is a long one.
    client = GroqClient(api_key=KEY, timeout=600, max_retries=0, base_url="http://localhost:9")
    stuck = lambda: [t for t in threading.enumerate() if t.name == "provider-lookup"]

    try:
        results = _run_together([lambda: client.generate("p")] * 8)
        # Three wait for a lookup that does not end, so only our limit can stop them. The
        # other five are refused.
        kinds = [type(outcome) for outcome, _ in results]
        assert (kinds.count(ProviderTimeout), kinds.count(ProviderError)) == (3, 5)
        assert len(stuck()) == 3
    finally:
        release.set()
    # Each slot comes back once its lookup ends, so the limit is not used up for good.
    assert _wait_until(lambda: not stuck())
    assert provider_client._lookup_slots._value == 3


# A program of its own, because only a program that ends can show that nothing holds it up.
STUCK_PROGRAM = """
import asyncio, socket, threading, time
from src.generation import groq_client, provider_client

started, begun = threading.Event(), []

def never_ends(*_args, **_kwargs):
    started.set()
    threading.Event().wait()

def begin_and_wait_for_the_lookup(request, loop, begin=asyncio.run_coroutine_threadsafe):
    begun.append(time.monotonic())  # The limit counts from here.
    call = begin(request, loop)
    started.wait()
    return call

socket.getaddrinfo = never_ends
asyncio.run_coroutine_threadsafe = begin_and_wait_for_the_lookup
provider_client.LATENCY_BUDGET = 1.0
try:
    # A long SDK timeout, so only our own limit can end the call.
    groq_client.GroqClient(
        api_key='k', timeout=600, base_url='http://localhost:9'
    ).generate('p')
except provider_client.ProviderTimeout:
    early = time.monotonic() - begun[0] < 0.5
    stuck = [thread.name for thread in threading.enumerate()].count('provider-lookup')
    print('abandoned', 'too early' if early else 'at the limit', 'with', stuck, 'stuck lookup')
"""


def test_a_stuck_call_does_not_hold_up_shutdown():
    # The first call in a program asks Windows for its version and loads modules before the
    # lookup. On a busy computer that can use up the whole limit, so the program waits for the
    # lookup to start, however long it takes. The lookup never ends: without our limit, or if
    # the exit waited for it, the program would run until the timeout below.
    environment = {**os.environ, "NO_PROXY": "*"}

    done = subprocess.run([sys.executable, "-c", STUCK_PROGRAM], cwd=ROOT, env=environment,
                          capture_output=True, text=True, timeout=120)

    assert (done.stdout.strip(), done.stderr, done.returncode) == (
        "abandoned at the limit with 1 stuck lookup", "", 0
    )


def test_a_short_failure_is_still_retried(server):
    result = server.client().generate("fail-once")

    assert result.text == "reply to fail-once"
    assert (result.prompt_tokens, result.completion_tokens) == (7, 3)
    assert len(server.prompts) == 2


def test_threads_sharing_one_client_each_get_their_own_reply(server):
    client = server.client()
    prompts = [f"question {number}" for number in range(20)]

    results = _run_together([lambda p=p: client.generate(p).text for p in prompts])

    assert [outcome for outcome, _ in results] == [f"reply to {p}" for p in prompts]


def test_a_client_that_is_no_longer_used_closes_its_connection(server):
    # A caller may drop a client without closing it. That must not leave a socket open.
    client = server.client()
    client.generate("hello")
    assert not server.closed.is_set()

    del client
    gc.collect()

    assert server.closed.wait(2)


@pytest.mark.parametrize("key", [KEY, f"{KEY}\r\nX-Other: 1", f"{KEY}-é"], ids=ascii)
def test_no_part_of_an_error_contains_the_key(server, key):
    # The first key is quoted back by the provider. The others cannot be sent as a
    # header, and the HTTP library quotes the header in its own error.
    client = server.client(api_key=key, max_retries=0)

    with pytest.raises(ProviderError) as caught:
        client.generate("reject")

    error = caught.value
    shown = "".join(traceback.format_exception(error)) + repr(error) + repr(vars(error))
    assert KEY not in shown
    # An error report may follow these links even when a traceback hides them.
    assert error.__cause__ is None
    assert error.__context__ is None


def test_an_error_says_what_kind_of_failure_it_was(server):
    with pytest.raises(ProviderError, match=r"AuthenticationError \(HTTP 401\)"):
        server.client().generate("reject")


def test_an_error_carries_the_http_status_as_a_number(server, monkeypatch):
    # The evaluation runner must wait after a rate limit but stop at a wrong key.
    client = server.client(max_retries=0)

    with pytest.raises(ProviderError) as rejected:
        client.generate("reject")
    with pytest.raises(ProviderError) as limited:
        client.generate("retry-after:9")

    assert rejected.value.status_code == 401
    assert limited.value.status_code == 429
    # The number is the only thing kept from the provider.
    assert vars(rejected.value) == {"status_code": 401}


def test_an_error_without_a_response_has_no_status(server, monkeypatch):
    unsendable = server.client(api_key=f"{KEY}-é", max_retries=0)
    with pytest.raises(ProviderError) as failed:
        unsendable.generate("p")
    assert failed.value.status_code is None

    monkeypatch.setattr(provider_client, "LATENCY_BUDGET", 1.0)
    with pytest.raises(ProviderTimeout) as stopped:
        server.client().generate("stall")
    assert stopped.value.status_code is None


def test_a_status_that_is_not_a_number_is_not_kept():
    # Only a number is safe to keep; text from a provider could be anything, even the key.
    class Odd(Exception):
        status_code = KEY

    def factory(**_kwargs):
        def create(**_request):
            raise Odd()

        completions = type("Completions", (), {"create": staticmethod(create)})()
        return type("SDK", (), {"chat": type("Chat", (), {"completions": completions})()})()

    with pytest.raises(ProviderError) as caught:
        GroqClient(api_key=KEY, client_factory=factory).generate("p")

    assert caught.value.status_code is None
    assert KEY not in str(caught.value)
