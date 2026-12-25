"""Slow answers must not hold up sign-in or the health checks (NFR-14)."""

import time
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Event, Lock

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.api.limits import Limits
from src.core.chunk_store import ChunkStore
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from src.retrieval.live_index import LiveIndex
from tests.hashes import hashed
from tests.replies import model_reply

SECRET = "test-only-signing-secret-at-least-32-bytes"
PAGE = Chunk("company/a.md#000", "company/a.md", "general", "holiday form")
SLOW_CALLS = 60
# Long enough for a busy build machine, short enough that a blocked service fails quickly.
PATIENCE = 8


class SlowModel:
    """Answers only when the test says so, and counts the calls that are waiting."""

    def __init__(self):
        self.release = Event()
        self.waiting = 0
        self._lock = Lock()

    def generate(self, _prompt):
        with self._lock:
            self.waiting += 1
        self.release.wait(30)
        return Completion(model_reply("company/a.md#000"), 4, 2)


@pytest.fixture(autouse=True)
def log(tmp_path, monkeypatch):
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))


@pytest.fixture
def auth():
    return TokenAuth(
        SECRET, {"alice": (hashed("test-password"), "new_hire")}, company_sign_in=True
    )


def sign_in(client):
    return client.post("/auth/login", json={"username": "alice", "password": "test-password"})


@pytest.fixture
def busy(auth):
    """A running service with 60 different people waiting for the model."""
    model = SlowModel()
    app = create_app(
        chunks=[PAGE], client_factory=lambda: model, auth=auth, limits=Limits(at_once=SLOW_CALLS)
    )

    def ask(client, number):
        token = auth.issue(f"person{number}", "new_hire")
        return client.post(
            "/ask", json={"question": "holiday"}, headers={"Authorization": f"Bearer {token}"}
        )

    with TestClient(app) as client, ThreadPoolExecutor(SLOW_CALLS + 1) as pool:
        questions = [pool.submit(ask, client, n) for n in range(SLOW_CALLS)]
        try:
            deadline = time.monotonic() + PATIENCE
            while model.waiting < SLOW_CALLS and time.monotonic() < deadline:
                time.sleep(0.02)
            yield client, model, questions, lambda: pool.submit(ask, client, "extra")
        finally:
            # Always, or the waiting threads would keep a failed test from ending.
            model.release.set()
            wait(questions, timeout=30)


def test_the_configured_number_of_questions_really_runs_at_once(busy):
    _client, model, questions, _ask = busy

    assert model.waiting == SLOW_CALLS
    model.release.set()
    replies = [question.result(timeout=30) for question in questions]
    assert [reply.status_code for reply in replies] == [200] * SLOW_CALLS
    assert all(reply.json()["found"] for reply in replies)


@pytest.mark.parametrize("what", ["sign-in", "/health/live", "/health/ready"])
def test_sign_in_and_health_answer_within_half_a_second_meanwhile(busy, what):
    client, model, _questions, _ask = busy
    send = (lambda: sign_in(client)) if what == "sign-in" else (lambda: client.get(what))

    def timed():
        started = time.perf_counter()
        status = send().status_code
        return status, time.perf_counter() - started

    results = []
    # One helper thread, so a blocked service fails here instead of hanging the test.
    with ThreadPoolExecutor(1) as helper:
        try:
            for _ in range(20):
                results.append(helper.submit(timed).result(timeout=PATIENCE))
        except TimeoutError:
            pytest.fail(f"{what} did not answer while {model.waiting} questions were waiting")
        finally:
            still_waiting = not model.release.is_set()
            model.release.set()

    assert still_waiting
    assert {status for status, _ in results} == {200}
    # 95% of 20 is 19, so one slow reply is allowed.
    assert sorted(seconds for _, seconds in results)[18] < 0.5


def test_a_question_over_the_limit_is_refused_at_once_instead_of_queued(busy):
    _client, model, _questions, ask = busy
    assert model.waiting == SLOW_CALLS

    refused = ask().result(timeout=PATIENCE)

    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == "1"


# --- "is it running" and "can it answer" are different questions -------------------


@pytest.fixture
def stored(auth, tmp_path):
    database = tmp_path / "chunks.db"
    store = ChunkStore(str(database))
    store.replace_document(PAGE.document_id, [PAGE])
    store.close()
    with TestClient(create_app(db_path=str(database), client_factory=SlowModel, auth=auth)) as client:
        yield client, database


def test_a_lost_database_means_not_ready_but_still_running(stored):
    client, database = stored
    assert client.get("/health/ready").json() == {"status": "ok"}

    database.unlink()

    # A restart cannot bring the documents back, so it must not be asked for.
    live, ready = client.get("/health/live"), client.get("/health/ready")
    assert (live.status_code, live.json()) == (200, {"status": "ok"})
    assert (ready.status_code, ready.json()) == (503, {"status": "unavailable"})


def test_the_running_check_never_touches_the_documents(stored, monkeypatch):
    client, _database = stored
    touched = []
    monkeypatch.setattr(LiveIndex, "get", lambda _self: touched.append("index"))
    monkeypatch.setattr("src.api.health.sqlite3.connect", lambda *_a, **_k: touched.append("database"))

    assert client.get("/health/live").status_code == 200
    assert touched == []


def test_the_running_check_answers_when_every_worker_thread_is_taken(stored, monkeypatch):
    client, _database = stored
    release, stuck, lock = Event(), [], Lock()

    def hang(_self):
        with lock:
            stuck.append(1)
        release.wait(30)
        raise OSError

    monkeypatch.setattr(LiveIndex, "get", hang)
    with ThreadPoolExecutor(46) as pool:
        try:
            # /health is used because it exists already and shares the same threads.
            checks = [pool.submit(client.get, "/health") for _ in range(45)]
            deadline = time.monotonic() + PATIENCE
            while len(stuck) < 40 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(stuck) >= 40
            reply = pool.submit(client.get, "/health/live").result(timeout=PATIENCE)
        finally:
            release.set()
            wait(checks, timeout=30)

    assert reply.status_code == 200


def test_the_old_health_address_still_means_ready(stored):
    client, database = stored
    assert client.get("/health").json() == client.get("/health/ready").json() == {"status": "ok"}

    database.unlink()

    assert client.get("/health").status_code == client.get("/health/ready").status_code == 503
