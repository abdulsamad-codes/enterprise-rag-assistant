"""The service makes one model client, uses it for every question, and closes it.

The slow work of a first call happens at startup, so nobody waits for it. The real groq SDK
talks to a server on this machine, so no key and no internet are needed.
"""

import asyncio
import json
import os
import platform
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.api.limits import Limits
from src.generation import groq_client, provider_client
from src.generation.answer import Completion
from src.generation.groq_client import GroqClient
from src.generation.provider import ProviderError
from src.generation.shared_client import SharedClient
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_reply

KEY = "gsk-test-key-not-real"
PAGE = Chunk("company/a.md#000", "company/a.md", "general", "holiday")
MISSING_KEY = "GROQ_API_KEY is not set. Export it in the environment before asking."
# Seconds. Only a test that fails waits this long.
PATIENCE = 30


def answer_to(prompt):
    """Answer with the number in the question, so a mixed-up reply shows."""
    number = re.search(r"holiday (\w+)", prompt)
    return model_reply(
        PAGE.chunk_id, answer=f"Answer {number[1] if number else 'without a number'}."
    )


class Model:
    """A stand-in for GroqClient that remembers what the service did with it."""

    def __init__(self):
        self.closed = 0
        self.calls = 0

    def prepare(self):
        pass

    def generate(self, prompt):
        assert not self.closed, "a closed client was used"
        self.calls += 1
        return Completion(answer_to(prompt), 4, 2)

    def close(self):
        self.closed += 1


class Factory:
    """Makes clients and keeps them all."""

    def __init__(self, kind=Model):
        self.kind = kind
        self.made = []

    def __call__(self):
        client = self.kind()
        self.made.append(client)
        return client


@pytest.fixture(autouse=True)
def environment(monkeypatch, tmp_path):
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    monkeypatch.setenv("GROQ_API_KEY", KEY)
    monkeypatch.delenv("API_DOCS", raising=False)
    # A proxy configured on the machine must not receive these requests.
    monkeypatch.setenv("NO_PROXY", "*")


@pytest.fixture
def provider():
    """A server on this machine that answers, refuses or stalls, as the question asks."""
    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 128

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # Keeps the connection open between requests.

        def setup(self):
            super().setup()
            with running.lock:
                running.opened += 1

        def finish(self):
            with running.lock:
                running.ended += 1
            running.changed.set()
            try:
                super().finish()
            except OSError:
                pass  # The client went away first.

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = body["messages"][0]["content"]
            if "holiday stall" in prompt:
                running.release.wait(PATIENCE * 2)
                self.close_connection = True
            elif "holiday refuse" in prompt:
                # Real providers quote the key back like this.
                self.send(401, {"error": {"message": f"Invalid API key {KEY}"}})
            else:
                self.send(200, {
                    "id": "1", "object": "chat.completion", "created": 1, "model": "m",
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {
                        "role": "assistant", "content": answer_to(prompt)}}],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
                })

        def send(self, status, content):
            data = json.dumps(content).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    with Server(("127.0.0.1", 0), Handler) as running:
        running.lock, running.changed = threading.Lock(), threading.Event()
        running.release = threading.Event()
        running.opened = running.ended = 0
        threading.Thread(target=running.serve_forever, args=(0.05,), daemon=True).start()
        # Makes a client that talks to this server.
        running.client = partial(
            GroqClient, base_url=f"http://127.0.0.1:{running.server_address[1]}"
        )
        yield running
        running.release.set()
        running.shutdown()


@pytest.fixture
def slow_checks(monkeypatch):
    """Record in which phase Python asks the operating system for its version."""
    seen = {"phase": "startup", "startup": 0, "question": 0}

    def uname():
        seen[seen["phase"]] += 1
        return ("Linux", "computer", "1", "1", "x86_64")

    # Python asks once and remembers; other tests in this process may have asked already.
    # Windows has no os.uname, and the platform module prefers it where it exists.
    monkeypatch.setattr(platform, "_uname_cache", None)
    monkeypatch.setattr(platform, "_platform_cache", {})
    monkeypatch.setattr(os, "uname", uname, raising=False)
    return seen


def service(client_factory, **changes):
    auth = TokenAuth("test-only-signing-secret-at-least-32-bytes",
                     {"alice": (hashed("test-password"), "new_hire")}, company_sign_in=True)
    app = create_app(chunks=[PAGE], client_factory=client_factory, auth=auth, **changes)
    app.state.test_auth = auth
    return app


def ask(client, word="one", user="alice"):
    token = client.app.state.test_auth.issue(user, "new_hire")
    return client.post("/ask", json={"question": f"holiday {word}"},
                       headers={"Authorization": f"Bearer {token}"})


def finishes(work):
    """Run work in a thread, and say whether it ended. A hang must fail, not block the suite."""
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(PATIENCE)
    return not thread.is_alive()


# --- one client for every question


def test_startup_and_questions_use_the_same_client():
    factory = Factory()

    with TestClient(service(factory)) as client:
        replies = [ask(client, word).json()["answer"] for word in ("one", "two", "three")]

    assert replies == ["Answer one.", "Answer two.", "Answer three."]
    assert len(factory.made) == 1
    assert factory.made[0].calls == 3


def test_many_questions_at_once_share_the_client():
    together = threading.Barrier(12)

    class Busy(Model):
        def generate(self, prompt):
            together.wait(PATIENCE)  # Passes only once all twelve questions are here.
            return super().generate(prompt)

    factory = Factory(Busy)
    with TestClient(service(factory, limits=Limits(at_once=12))) as client:
        with ThreadPoolExecutor(12) as pool:
            replies = list(pool.map(lambda n: ask(client, f"n{n}", f"person{n}"), range(12)))

    # Everybody gets the answer to their own question.
    assert [reply.json()["answer"] for reply in replies] == [f"Answer n{n}." for n in range(12)]
    assert len(factory.made) == 1


def test_first_questions_at_once_make_one_client_even_without_startup():
    # Without the startup step the first question makes the client, and several can be first.
    slow = threading.Event()

    class Slow(Factory):
        def __call__(self):
            slow.wait(0.3)  # Long enough for the others to arrive and make their own.
            return super().__call__()

    factory = Slow()
    client = TestClient(service(factory))
    with ThreadPoolExecutor(6) as pool:
        replies = list(pool.map(lambda n: ask(client, f"n{n}", f"person{n}"), range(6)))

    assert [reply.status_code for reply in replies] == [200] * 6
    assert len(factory.made) == 1


def test_questions_one_after_another_use_one_connection(provider):
    with TestClient(service(provider.client)) as client:
        replies = [ask(client, word).json()["answer"] for word in ("one", "two", "three")]

    assert replies == ["Answer one.", "Answer two.", "Answer three."]
    assert provider.opened == 1


# --- a call that goes wrong


def test_a_failed_call_does_not_harm_the_next(provider):
    factory = Factory(provider.client)

    with TestClient(service(factory)) as client:
        codes = [ask(client, word).status_code for word in ("refuse", "one", "refuse", "two")]

    assert codes == [503, 200, 503, 200]
    assert len(factory.made) == 1


def test_an_abandoned_call_does_not_harm_the_next(provider, monkeypatch):
    factory = Factory(provider.client)

    with TestClient(service(factory)) as client:
        monkeypatch.setattr(provider_client, "LATENCY_BUDGET", 1.0)
        assert ask(client, "stall").status_code == 503
        # Back to a long limit, so a busy computer cannot fail the good call.
        monkeypatch.setattr(provider_client, "LATENCY_BUDGET", 60.0)
        after = ask(client, "one")

    assert (after.status_code, after.json()["answer"]) == (200, "Answer one.")
    assert len(factory.made) == 1


# --- the slow version check


def test_the_version_check_happens_at_startup_and_not_during_a_question(provider, slow_checks):
    with TestClient(service(provider.client)) as client:
        slow_checks["phase"] = "question"
        assert ask(client).status_code == 200

    assert slow_checks["startup"] >= 1
    assert slow_checks["question"] == 0


def test_preparing_a_client_asks_the_provider_nothing(provider, slow_checks):
    # A provider that is down must not stop the service from starting.
    provider.client().prepare()

    assert slow_checks["startup"] >= 1
    assert provider.opened == 0


# --- closing


def test_shutdown_closes_the_client_once():
    factory = Factory()

    with TestClient(service(factory)) as client:
        ask(client)
        assert factory.made[0].closed == 0

    assert [client.closed for client in factory.made] == [1]


def test_a_service_that_starts_again_makes_a_new_client():
    factory = Factory()
    app = service(factory)

    for word in ("one", "two"):
        with TestClient(app) as client:
            assert ask(client, word).json()["answer"] == f"Answer {word}."

    assert [client.closed for client in factory.made] == [1, 1]


def test_shutdown_closes_the_connections(provider):
    factory = Factory(provider.client)  # Keeps the client, so only closing it ends the connection.

    with TestClient(service(factory)) as client:
        assert ask(client).status_code == 200
        assert (provider.opened, provider.ended) == (1, 0)

    assert provider.changed.wait(PATIENCE)
    assert provider.ended == 1


def test_a_closed_client_refuses_instead_of_opening_a_connection(provider):
    client = provider.client()
    client.generate("holiday one")
    client.close()
    client.close()  # Closing twice does no harm.

    with pytest.raises(ProviderError):
        client.generate("holiday two")
    assert provider.opened == 1


def test_a_connection_that_does_not_close_cannot_hold_up_shutdown(provider):
    never = threading.Event()

    def stuck_sdk(**settings):
        sdk = groq_client._default_factory(**settings)

        async def close():
            while not never.is_set():
                await asyncio.sleep(0.05)

        sdk.close = close
        return sdk

    client = provider.client(client_factory=stuck_sdk)
    client.generate("holiday one")
    try:
        assert hasattr(client, "close")
        assert finishes(client.close)
    finally:
        never.set()


def test_a_client_that_cannot_close_does_not_break_shutdown_or_show_the_key(caplog, capfd):
    class Broken(Model):
        def close(self):
            super().close()
            raise RuntimeError(f"could not close the connection for {KEY}")

    factory = Factory(Broken)
    with TestClient(service(factory)) as client:
        ask(client)

    assert [client.closed for client in factory.made] == [1]
    assert KEY not in caplog.text + "".join(capfd.readouterr())


# --- a missing key, and the key itself


def test_a_missing_key_stops_startup_with_the_same_message(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY")

    with pytest.raises(RuntimeError) as caught:
        with TestClient(service(GroqClient)):
            pass

    assert str(caught.value) == MISSING_KEY
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_missing_key_is_not_remembered(provider, monkeypatch):
    # Without the startup step, as today: each question fails until the key is there.
    client = TestClient(service(provider.client))
    monkeypatch.delenv("GROQ_API_KEY")
    without = ask(client)
    monkeypatch.setenv("GROQ_API_KEY", KEY)

    assert (without.status_code, without.json()) == (503, {"detail": "service unavailable"})
    assert ask(client).status_code == 200


# Our own ValueErrors are shown in full, so a library's must not be taken for one of them.
@pytest.mark.parametrize("kind", [RuntimeError, ValueError])
def test_a_failure_while_preparing_stops_startup_without_showing_the_key(kind):
    class Broken(Model):
        def prepare(self):
            raise kind(f"no version for {KEY}")

    with pytest.raises(RuntimeError) as caught:
        with TestClient(service(Broken)):
            pass

    assert str(caught.value) == f"The model client could not be created: {kind.__name__}"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_the_key_never_reaches_a_reply_a_log_or_the_screen(provider, tmp_path, caplog, capfd):
    caplog.set_level("DEBUG")
    with TestClient(service(provider.client)) as client:
        replies = [ask(client, word).text for word in ("refuse", "one")]

    log = (tmp_path / "queries.jsonl").read_text(encoding="utf-8")
    assert '"unavailable"' in log  # The refused question is in the log, without the reason.
    assert KEY not in "".join(replies) + log + caplog.text + "".join(capfd.readouterr())


def test_a_client_with_nothing_to_prepare_or_close_still_works():
    # LLMClient promises only generate(), so another provider need not have the rest.
    class Plain:
        def generate(self, prompt):
            return Completion(answer_to(prompt), 4, 2)

    with TestClient(service(Plain)) as client:
        assert ask(client).json()["answer"] == "Answer one."


# --- the class on its own


def test_a_client_that_could_not_be_made_is_tried_again():
    outcomes = [ValueError("no key"), Model()]

    def factory():
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    shared = SharedClient(factory)
    with pytest.raises(ValueError, match="no key"):
        shared.get()

    assert shared.get() is shared.get()


def test_closing_before_any_use_makes_no_client():
    factory = Factory()

    SharedClient(factory).close()

    assert factory.made == []


def test_a_question_that_needs_a_client_does_not_wait_for_an_old_one_to_close():
    closing, may_end = threading.Event(), threading.Event()

    class SlowToClose(Model):
        def close(self):
            closing.set()
            may_end.wait(PATIENCE)

    shared = SharedClient(SlowToClose)
    old = shared.get()
    thread = threading.Thread(target=shared.close, daemon=True)
    thread.start()
    try:
        assert closing.wait(PATIENCE)
        new = []
        assert finishes(lambda: new.append(shared.get()))
        assert new[0] is not old
    finally:
        may_end.set()
        thread.join(PATIENCE)
