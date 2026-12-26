"""Where a provider's client may send things, what it may log, and how it reads a reply.

The first part holds for every provider. The second part checks GroqClient with the real SDK
against a server on this machine. Nothing here can reach the internet.
"""

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from src.generation import provider, provider_client
from src.generation.groq_client import GroqClient
from src.generation.provider import (
    ProviderError,
    ProviderTimeout,
    UnfinishedReply,
    checked_address,
    no_debug_logs,
)

ROOT = Path(__file__).resolve().parents[1]
KEY = "gsk-test-key-not-real"
PRIVATE = "PRIVATE-SALARY-TABLE"

SAFE_ADDRESSES = [
    "https://api.example.com", "https://gateway.example.com:8443/v1",
    "http://127.0.0.1:8080", "http://localhost:8080", "http://[::1]:8080",
]
UNSAFE_ADDRESSES = [
    "http://api.example.com",
    # Hosts that only look like this machine.
    "http://127.0.0.1.example.com", "http://localhost.example.com",
    "http://127.0.0.1@example.com", "http://example.com#@127.0.0.1",
    "https://api.example.com:port", "ftp://127.0.0.1", "api.example.com", "https://", "", " ",
    # A password in an address ends up in logs.
    "https://name:hidden-word@api.example.com",
]


# --- for every provider ---


@pytest.mark.parametrize("address", SAFE_ADDRESSES)
def test_a_safe_address_is_accepted_unchanged(address):
    assert checked_address(address) == address


@pytest.mark.parametrize("address", UNSAFE_ADDRESSES, ids=repr)
def test_an_unsafe_address_is_refused_without_repeating_it(address):
    with pytest.raises(ValueError) as refused:
        checked_address(address)

    assert "https" in str(refused.value)
    assert "example.com" not in str(refused.value)
    assert "hidden-word" not in str(refused.value)


def test_a_librarys_debug_messages_can_be_switched_off(monkeypatch):
    library, part = logging.getLogger("a-library"), logging.getLogger("a-library.http")
    monkeypatch.setattr(library, "level", logging.NOTSET)
    library.setLevel(logging.DEBUG)

    no_debug_logs("a-library")

    assert not part.isEnabledFor(logging.DEBUG)
    assert part.isEnabledFor(logging.WARNING)


def test_a_library_that_is_already_quieter_stays_so(monkeypatch):
    library = logging.getLogger("a-library")
    monkeypatch.setattr(library, "level", logging.ERROR)

    no_debug_logs("a-library")

    assert library.level == logging.ERROR


def test_provider_errors_do_not_belong_to_one_provider():
    # The API, the command line and the evaluation catch these for any provider.
    assert provider_client.ProviderError is ProviderError
    assert issubclass(ProviderTimeout, ProviderError)
    assert issubclass(UnfinishedReply, ProviderError)


# --- Groq: where the key and the documents go ---


@pytest.fixture
def looked_up(monkeypatch):
    """Record every host a call wants to reach, and let none of them be found."""
    hosts = []

    def refuse(host, *_args, **_more):
        hosts.append(host.decode() if isinstance(host, bytes) else host)
        raise OSError("no network in this test")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setenv("NO_PROXY", "*")
    return hosts


@pytest.mark.parametrize("address", ["https://elsewhere.invalid", "http://elsewhere.invalid"])
def test_the_environment_cannot_send_the_key_elsewhere(monkeypatch, looked_up, address):
    monkeypatch.setenv("GROQ_BASE_URL", address)

    with pytest.raises(ProviderError):
        GroqClient(api_key=KEY, max_retries=0).generate(PRIVATE)

    assert set(looked_up) == {"api.groq.com"}


@pytest.mark.parametrize("address", UNSAFE_ADDRESSES, ids=repr)
def test_groq_refuses_an_unsafe_address_before_a_client_exists(address):
    made = []

    with pytest.raises(ValueError) as refused:
        GroqClient(api_key=KEY, base_url=address, client_factory=lambda **more: made.append(more))

    assert made == []
    assert KEY not in str(refused.value)


# --- Groq: what the SDK writes to the log ---

# The SDK reads GROQ_LOG once, when it is loaded, so this needs a program of its own.
DEBUG_PROGRAM = f"""
import socket
def refuse(*_args, **_more):
    raise OSError("no network in this test")
socket.getaddrinfo = refuse
from src.generation.groq_client import GroqClient
from src.generation.provider import ProviderError
try:
    GroqClient(api_key={KEY!r}, max_retries=0).generate({PRIVATE!r})
except ProviderError:
    print("called")
"""


def test_the_debug_setting_of_the_sdk_does_not_log_the_prompt():
    done = subprocess.run(
        [sys.executable, "-c", DEBUG_PROGRAM], cwd=ROOT, capture_output=True, text=True,
        env={**os.environ, "GROQ_LOG": "debug", "NO_PROXY": "*"}, timeout=120,
    )

    assert (done.returncode, done.stdout.strip()) == (0, "called")
    assert PRIVATE not in done.stderr
    assert KEY not in done.stderr


def test_a_server_that_logs_everything_does_not_log_the_prompt(looked_up, caplog, monkeypatch):
    # Without a level of its own, the SDK takes the one of the whole program.
    monkeypatch.setattr(logging.getLogger("groq"), "level", logging.NOTSET)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ProviderError):
        GroqClient(api_key=KEY, max_retries=0).generate(PRIVATE)

    assert PRIVATE not in caplog.text


# --- Groq: reading the reply ---


@pytest.fixture
def server(monkeypatch):
    """Answers with running.body, running.wait seconds after each request."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            running.sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            running.requests += 1
            time.sleep(running.wait)
            data = running.body.encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", running.kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass  # The client went away first.

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as running:
        running.daemon_threads = True
        running.requests, running.wait, running.kind = 0, 0, "application/json"
        running.body = body()
        address = f"http://127.0.0.1:{running.server_address[1]}"
        threading.Thread(target=running.serve_forever, args=(0.05,), daemon=True).start()
        monkeypatch.setenv("NO_PROXY", "*")
        running.client = GroqClient(api_key=KEY, base_url=address)
        yield running
        running.shutdown()


def body(content='{"answer": "Use the', reason="stop", **changes):
    return json.dumps({
        "id": "1", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "finish_reason": reason,
                     "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 4000, "completion_tokens": 900, "total_tokens": 4900},
        **changes,
    })


@pytest.mark.parametrize("reply", [
    body(reason="length"),
    body(content=None, reason="length"),
    body(content=None, reason="content_filter"),
    body(reason="tool_calls"),
    body(reason=None),
    body(reason=f"a new reason {PRIVATE}"),
    body(content=None),
    body(content=""),
    body(choices=[]),
], ids=["cut off", "cut off before it began", "filtered", "a tool", "no reason", "unknown reason",
        "no text", "empty text", "no choices"])
def test_a_reply_that_did_not_finish_is_a_failure_with_its_cost(server, reply):
    server.body = reply

    with pytest.raises(ProviderError) as failure:
        server.client.generate("p")

    assert (failure.value.prompt_tokens, failure.value.completion_tokens) == (4000, 900)
    assert PRIVATE not in str(failure.value)
    # It was paid for, so it is not asked again behind the caller's back (design rule 7).
    assert server.requests == 1


def test_a_reply_that_is_not_json_is_a_provider_failure(server):
    server.kind, server.body = "text/html", f"<h1>{PRIVATE}</h1>"

    with pytest.raises(ProviderError) as failure:
        server.client.generate("p")

    assert PRIVATE not in str(failure.value)


def test_a_finished_reply_is_passed_on(server):
    reply = server.client.generate("p")

    assert (reply.text, reply.prompt_tokens, reply.completion_tokens) == (
        '{"answer": "Use the', 4000, 900)


def test_a_slow_reply_within_the_limit_is_used(server):
    # The first call of a program loads modules, so it is made before the slow one.
    server.client.generate("p")
    server.requests, server.wait = 0, 4.6

    assert server.client.generate("p").completion_tokens == 900
    # One request: a second one would be paid for too.
    assert server.requests == 1


# --- the length of a reply ---


def test_each_request_limits_the_length_of_the_reply(server):
    server.client.generate("p")

    # The limit belongs to every provider. Only the name of the field is Groq's.
    assert server.sent["max_completion_tokens"] == provider.MAX_REPLY_TOKENS
    # Groq's older name for the same thing. Sending both would leave open which one counts.
    assert "max_tokens" not in server.sent


def test_the_longest_reply_can_arrive_before_the_time_limit():
    # Groq publishes about 500 tokens a second for this model. A longer reply would be paid
    # for and then thrown away by the time limit.
    assert 1024 <= provider.MAX_REPLY_TOKENS <= 500 * provider_client.LATENCY_BUDGET * 0.8


def test_a_reply_cut_off_by_its_length_is_a_failure_even_if_it_can_be_read(server):
    server.body = body('{"answered": true, "answer": "Yes.", "citations": ["a#000"]}', "length")

    with pytest.raises(provider.UnfinishedReply) as failure:
        server.client.generate("p")

    assert failure.value.completion_tokens == 900
    assert server.requests == 1
