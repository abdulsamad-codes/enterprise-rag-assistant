"""The real Anthropic and OpenAI libraries against an HTTP server on this machine (FR-23).

test_model_provider.py checks our side with stand-ins. Here the libraries write the requests,
read the replies, retry and time out themselves. No key and no internet needed. The packages
come from requirements-providers.txt, and each test is skipped without its package.
"""

import gc
import importlib.util
import json
import logging
import os
import socketserver
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import pytest

from src.generation import provider_client
from src.generation.answer import Completion
from src.generation.citations import REPLY_SCHEMA
from src.generation.model_client import model_client
from src.generation.provider import (
    MAX_REPLY_TOKENS,
    ProviderError,
    ProviderTimeout,
    UnfinishedReply,
)
from tests.replies import model_reply
from tests.test_groq_deadline import _abandon_only_after, _run_together

KEY = "test-key-not-real"
PRIVATE = "PRIVATE-SALARY-TABLE"
ROOT = Path(__file__).resolve().parents[1]


def anthropic_body(text, end="end_turn"):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "m",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "s"},
            {"type": "text", "text": text},
        ],
        "stop_reason": end, "stop_sequence": None,
        "usage": {"input_tokens": 7, "output_tokens": 3},
    }


def openai_body(text, end="completed", kind="output_text"):
    part = {"type": kind, "refusal" if kind == "refusal" else "text": text}
    if kind == "output_text":
        part["annotations"] = []
    return {
        "id": "resp_1", "object": "response", "created_at": 1, "model": "m", "status": end,
        "error": None, "incomplete_details": None, "instructions": None, "metadata": {},
        "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
        "output": [
            {"type": "reasoning", "id": "rs_1", "summary": []},
            {"type": "message", "id": "m_1", "role": "assistant", "status": "completed",
             "content": [part]},
        ],
        "usage": {"input_tokens": 7, "input_tokens_details": {"cached_tokens": 0},
                  "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 1},
                  "total_tokens": 10},
    }


BODIES = {"anthropic": anthropic_body, "openai": openai_body}
PATHS = {"anthropic": "/v1/messages", "openai": "/v1/responses"}
KEYS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
BOTH = [
    pytest.param(name, marks=pytest.mark.skipif(
        importlib.util.find_spec(name) is None,
        reason=f"{name} is not installed (requirements-providers.txt)",
    ))
    for name in PATHS
]


def _http(status, body, *headers, kind="application/json"):
    head = [f"HTTP/1.1 {status}", f"Content-Type: {kind}", f"Content-Length: {len(body)}"]
    return "\r\n".join([*head, *headers, "", ""]).encode() + body


class _Handler(socketserver.StreamRequestHandler):
    """Misbehaves as the prompt asks."""

    def handle(self):
        try:
            while self._one_request():
                pass
        except OSError:
            pass
        self.server.closed.set()

    def _one_request(self):
        first = self.rfile.readline().decode()
        if not first:
            return False
        headers = {}
        while (line := self.rfile.readline()) not in (b"\r\n", b""):
            name, _, value = line.decode().partition(":")
            headers[name.lower()] = value.strip()
        sent = json.loads(self.rfile.read(int(headers["content-length"])))
        path = first.split()[1]
        prompt = sent["input"] if "input" in sent else sent["messages"][0]["content"]
        with self.server.lock:
            self.server.requests.append((path, headers, sent))
            self.server.prompts.append(prompt)
            earlier = self.server.prompts.count(prompt) - 1
        body = BODIES["anthropic" if path.endswith("/messages") else "openai"]
        kind, _, detail = prompt.partition(":")
        if kind == "retry-after":
            self.wfile.write(_http("429 Too Many Requests", b"{}", f"Retry-After: {detail}"))
        elif kind == "fail-always" or (kind == "fail-once" and not earlier):
            self.wfile.write(_http("503 Service Unavailable", b"{}", "Retry-After: 0.1"))
        elif kind == "reject":
            quoted = {"error": {"type": "x", "message": f"Invalid API key {KEY} for {PRIVATE}"}}
            self.wfile.write(_http("401 Unauthorized", json.dumps(quoted).encode()))
        elif kind == "web-page":
            self.wfile.write(_http("200 OK", f"<h1>{PRIVATE}</h1>".encode(), kind="text/html"))
        elif kind == "end":
            self.wfile.write(_http("200 OK", json.dumps(body(model_reply("a"), detail)).encode()))
        elif kind == "refuse":
            # With a readable text beside it, so that only the refusal itself can tell.
            refusal = openai_body(PRIVATE, kind="refusal")
            refusal["output"] += openai_body(model_reply("a"))["output"][1:]
            self.wfile.write(_http("200 OK", json.dumps(refusal).encode()))
        elif kind == "stall":
            # Say nothing. This returns when the client closes the connection.
            return bool(self.rfile.read(1))
        elif kind == "trickle":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            # Each piece restarts the library's own timeout, so only our limit can end this.
            while True:
                self.wfile.write(b" ")
                time.sleep(0.1)
        else:
            self.wfile.write(_http("200 OK", json.dumps(body(f"reply to {prompt}")).encode()))
        return True


@pytest.fixture
def server(monkeypatch):
    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
        request_queue_size = 128

    def client(name, key=KEY):
        """Chosen by the settings, as a customer does it."""
        address = f"http://127.0.0.1:{running.server_address[1]}"
        monkeypatch.setenv("MODEL_PROVIDER", name)
        monkeypatch.setenv("MODEL_NAME", "the-model")
        monkeypatch.setenv(KEYS[name], key)
        # Each library adds the rest of the path. OpenAI's own address already holds /v1.
        monkeypatch.setenv("MODEL_ADDRESS", address + ("/v1" if name == "openai" else ""))
        return model_client()

    with Server(("127.0.0.1", 0), _Handler) as running:
        running.lock = threading.Lock()
        running.requests, running.prompts = [], []
        running.closed = threading.Event()
        running.client = client
        threading.Thread(target=running.serve_forever, args=(0.05,), daemon=True).start()
        # A proxy configured on the machine must not receive these requests.
        monkeypatch.setenv("NO_PROXY", "*")
        yield running
        running.shutdown()


@pytest.mark.parametrize("name", BOTH)
def test_the_library_sends_what_we_ask_and_reads_the_reply(server, name):
    text = "تنخواہ \"quoted\"\nsecond line"

    reply = server.client(name).generate(text)

    assert reply == Completion(f"reply to {text}", 7, 3)
    [(path, headers, sent)] = server.requests
    assert path == PATHS[name]
    assert headers["authorization"] == f"Bearer {KEY}"
    if name == "anthropic":
        expected = {
            "model": "the-model",
            "max_tokens": MAX_REPLY_TOKENS,
            "messages": [{"role": "user", "content": text}],
            "output_config": {
                "effort": "low", "format": {"type": "json_schema", "schema": REPLY_SCHEMA},
            },
        }
    else:
        expected = {
            "model": "the-model",
            "max_output_tokens": MAX_REPLY_TOKENS,
            "input": text,
            "store": False,
            "reasoning": {"effort": "low"},
            "text": {"format": {"type": "json_schema", "name": "reply", "strict": True,
                                "schema": REPLY_SCHEMA}},
        }
    # Exactly this: a field that a library added by itself would show up here.
    assert sent == expected


@pytest.mark.parametrize("name", BOTH)
def test_the_librarys_own_settings_change_neither_the_address_nor_the_key(
    server, monkeypatch, name
):
    for setting in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "OPENAI_ENDPOINT"):
        monkeypatch.setenv(setting, "https://elsewhere.invalid")
    for setting in ("ANTHROPIC_AUTH_TOKEN", "OPENAI_ADMIN_KEY", "OPENAI_AD_TOKEN"):
        monkeypatch.setenv(setting, "zebra-other-key")

    server.client(name).generate("p")

    [(_path, headers, _sent)] = server.requests
    assert headers["authorization"] == f"Bearer {KEY}"
    assert "zebra" not in " ".join(headers.values())


@pytest.mark.skipif(
    any(importlib.util.find_spec(name) is None for name in PATHS),
    reason="anthropic and openai are not both installed (requirements-providers.txt)",
)
def test_every_slow_provider_ends_within_the_real_budget(server):
    # At the full 8 seconds. All cases run together, so it takes 8 seconds and not 48.
    clients = {name: server.client(name) for name in PATHS}
    slow = [(name, prompt) for name in PATHS for prompt in ("retry-after:9", "stall", "trickle")]
    jobs = [lambda n=n, p=p: clients[n].generate(p) for n, p in slow]

    results = _run_together(jobs)

    assert provider_client.LATENCY_BUDGET == 8.0
    for case, (outcome, seconds) in zip(slow, results):
        assert isinstance(outcome, ProviderTimeout), (case, outcome)
        assert seconds <= 8.0, (case, seconds)


@pytest.mark.parametrize("name", BOTH)
def test_an_abandoned_call_closes_its_connection(server, monkeypatch, name):
    client = server.client(name)
    _abandon_only_after(monkeypatch, lambda: server.prompts)

    with pytest.raises(ProviderTimeout):
        client.generate("trickle")

    # The client is still alive here, so it is the cancellation that closed it.
    assert server.closed.wait(30)


@pytest.mark.parametrize("name", BOTH)
def test_a_short_failure_is_tried_once_more_and_not_twice(server, name):
    client = server.client(name)

    assert client.generate("fail-once").text == "reply to fail-once"
    with pytest.raises(ProviderError) as failure:
        client.generate("fail-always")

    assert failure.value.status_code == 503
    assert (server.prompts.count("fail-once"), server.prompts.count("fail-always")) == (2, 2)


@pytest.mark.parametrize("name", BOTH)
@pytest.mark.parametrize("key", [KEY, f"{KEY}\r\nX-Other: 1", f"{KEY}-é"], ids=ascii)
def test_no_part_of_an_error_contains_the_key_or_the_question(server, name, key):
    # The provider quotes the first key. The others are not valid in a header, and an HTTP
    # library may quote the header in its own error.
    with pytest.raises(ProviderError) as caught:
        server.client(name, key).generate(f"reject:{PRIVATE}")

    error = caught.value
    shown = "".join(traceback.format_exception(error)) + repr(error) + repr(vars(error))
    assert KEY not in shown and PRIVATE not in shown
    assert error.__cause__ is None and error.__context__ is None
    if key == KEY:
        assert error.status_code == 401


@pytest.mark.parametrize("name", BOTH)
def test_a_web_page_instead_of_a_reply_is_a_provider_failure(server, name):
    # A wrong MODEL_ADDRESS often leads to a page that answers everything with 200.
    with pytest.raises(ProviderError) as failure:
        server.client(name).generate("web-page")

    assert PRIVATE not in "".join(traceback.format_exception(failure.value))


@pytest.mark.parametrize("name", BOTH)
def test_a_reply_that_was_cut_off_is_paid_for_and_not_asked_again(server, name):
    end = "max_tokens" if name == "anthropic" else "incomplete"

    with pytest.raises(UnfinishedReply) as failure:
        server.client(name).generate(f"end:{end}")

    assert (failure.value.prompt_tokens, failure.value.completion_tokens) == (7, 3)
    assert len(server.requests) == 1


@pytest.mark.parametrize("name", [BOTH[1]])
def test_a_refusal_is_a_failure(server, name):
    with pytest.raises(UnfinishedReply) as failure:
        server.client(name).generate("refuse")

    assert PRIVATE not in str(failure.value)


@pytest.mark.parametrize("name", BOTH)
def test_threads_that_share_a_client_get_their_own_replies(server, name):
    client = server.client(name)
    prompts = [f"question {number}" for number in range(20)]

    results = _run_together([lambda p=p: client.generate(p).text for p in prompts])

    assert [outcome for outcome, _ in results] == [f"reply to {p}" for p in prompts]


@pytest.mark.parametrize("name", BOTH)
@pytest.mark.parametrize("how", ["closed", "dropped"])
def test_a_client_that_is_not_needed_any_more_closes_its_connection(server, name, how):
    client = server.client(name)
    client.prepare()
    assert server.requests == []
    client.generate("hello")
    assert not server.closed.is_set()

    if how == "closed":
        client.close()
    else:
        del client
        gc.collect()

    assert server.closed.wait(30)


@pytest.mark.parametrize("name", BOTH)
def test_a_program_that_logs_everything_does_not_log_the_prompt(server, caplog, monkeypatch, name):
    for logger in (name, "httpx2"):
        # Put back afterwards, because the level belongs to the whole program.
        monkeypatch.setattr(logging.getLogger(logger), "level", logging.NOTSET)
    caplog.set_level(logging.DEBUG)

    server.client(name).generate(PRIVATE)

    assert len(server.requests) == 1
    assert PRIVATE not in caplog.text and KEY not in caplog.text


# The libraries read their log setting once, when they are loaded, and a program has one tracing
# system, so this needs a program of its own. It reaches only the server of the test.
WATCHED_PROGRAM = """
import sys
from opentelemetry import trace

copied = []

class Span(trace.NonRecordingSpan):
    def is_recording(self):
        return True
    def set_attribute(self, key, value):
        copied.append((key, value))
    def set_attributes(self, attributes):
        copied.extend(attributes.items())
    def add_event(self, name, attributes=None, timestamp=None):
        copied.append((name, attributes))

class Tracer(trace.NoOpTracer):
    def start_span(self, name, *args, attributes=None, **more):
        copied.append((name, attributes))
        return Span(trace.INVALID_SPAN_CONTEXT)

class Tracers(trace.TracerProvider):
    def get_tracer(self, *args, **more):
        return Tracer()

trace.set_tracer_provider(Tracers())
from src.generation.model_client import model_client
print(model_client().generate(sys.argv[1]).text)
print("copied", copied)
"""


@pytest.mark.parametrize("name", BOTH)
def test_the_librarys_own_log_and_tracing_settings_do_not_copy_the_prompt(server, name):
    server.client(name)  # Puts the settings in place, which the program inherits.
    watched = {
        "ANTHROPIC_LOG": "debug", "OPENAI_LOG": "debug", "ANTHROPIC_OPEN_TELEMETRY": "true",
        "ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE": "content",
    }

    done = subprocess.run(
        [sys.executable, "-c", WATCHED_PROGRAM, PRIVATE], cwd=ROOT, capture_output=True,
        text=True, env={**os.environ, **watched}, timeout=120,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.splitlines() == [f"reply to {PRIVATE}", "copied []"]
    assert PRIVATE not in done.stderr and KEY not in done.stderr
