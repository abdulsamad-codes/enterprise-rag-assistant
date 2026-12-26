"""Security contracts for the API. No live provider or credentials are used."""

from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core.chunk_store import ChunkStore
from src.core.query_log import QueryLogger
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_reply


SECRET = "test-only-signing-secret-at-least-32-bytes"


class UnavailableProvider:
    def generate(self, _prompt):
        raise RuntimeError("provider failed with private details")


@pytest.fixture
def auth():
    return TokenAuth(
        secret=SECRET,
        users={"alice": (hashed("test-password"), "finance"), "bob": (hashed("test-password"), "new_hire")},
    )


@pytest.fixture
def client(auth):
    chunks = [
        Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "expense reimbursement")
    ]
    return TestClient(create_app(chunks=chunks, client_factory=UnavailableProvider, auth=auth))


def login(client, username):
    response = client.post("/auth/login", json={"username": username, "password": "test-password"})
    assert response.status_code == 200
    return {"Authorization": "Bearer " + response.json()["token"]}


def test_restricted_and_missing_documents_have_identical_responses(client):
    headers = login(client, "bob")

    restricted = client.post("/ask", json={"question": "reimbursement"}, headers=headers)
    missing = client.post("/ask", json={"question": "unmatchedxyz"}, headers=headers)

    assert restricted.status_code == missing.status_code == 200
    assert restricted.content == missing.content
    assert restricted.json() == {"answer": "not found", "citations": [], "sources": [], "found": False}


def test_invalid_signature_and_expired_token_are_indistinguishable(client):
    expired = jwt.encode(
        {"sub": "alice", "role": "finance", "exp": datetime.now(timezone.utc) - timedelta(minutes=1)},
        SECRET,
        algorithm="HS256",
    )
    invalid = jwt.encode(
        {"sub": "alice", "role": "finance", "exp": datetime.now(timezone.utc) + timedelta(minutes=1)},
        "different-test-signing-secret-at-least-32-bytes",
        algorithm="HS256",
    )

    def ask(token):
        return client.post(
            "/ask", json={"question": "reimbursement"}, headers={"Authorization": "Bearer " + token}
        )

    expired_response, invalid_response = ask(expired), ask(invalid)
    assert expired_response.status_code == invalid_response.status_code == 401
    assert expired_response.content == invalid_response.content


def test_provider_failure_is_service_unavailable(client):
    response = client.post("/ask", json={"question": "reimbursement"}, headers=login(client, "alice"))

    assert response.status_code == 503
    assert response.json() == {"detail": "service unavailable"}


def test_successful_answer_returns_only_the_public_response_fields(auth):
    from src.generation.answer import Completion

    class Provider:
        def generate(self, _prompt):
            return Completion(
                model_reply("finance/expenses.md#000", answer="Submit a receipt."),
                prompt_tokens=42,
                completion_tokens=10,
            )

    chunks = [Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "expense reimbursement")]
    client = TestClient(create_app(chunks=chunks, client_factory=Provider, auth=auth))

    response = client.post("/ask", json={"question": "reimbursement"}, headers=login(client, "alice"))

    assert response.status_code == 200
    assert response.json() == {
        "answer": "Submit a receipt.",
        "citations": ["finance/expenses.md#000"],
        "sources": [{
            "id": "finance/expenses.md#000", "title": None, "section": None, "page": None,
            "text": "expense reimbursement",
        }],
        "found": True,
    }


def test_question_cannot_override_the_token_role(client):
    response = client.post(
        "/ask", json={"question": "reimbursement", "role": "finance"}, headers=login(client, "bob")
    )

    assert response.status_code == 422


@pytest.mark.parametrize("question", ["", "   "])
def test_blank_questions_are_rejected(client, question):
    response = client.post("/ask", json={"question": question}, headers=login(client, "alice"))

    assert response.status_code == 422


def test_missing_token_is_rejected(client):
    assert client.post("/ask", json={"question": "reimbursement"}).status_code == 401


def test_health_reports_a_ready_index(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unavailable_index_returns_service_unavailable(auth, tmp_path):
    client = TestClient(create_app(db_path=str(tmp_path / "missing.db"), auth=auth))

    assert client.get("/health").status_code == 503
    response = client.post("/ask", json={"question": "policy"}, headers=login(client, "alice"))
    assert response.status_code == 503
    assert response.json() == {"detail": "service unavailable"}



def test_login_validation_does_not_echo_password(client):
    response = client.post("/auth/login", json={"password": "private-test-password"})

    assert response.status_code == 422
    assert "private-test-password" not in response.text


def test_index_is_loaded_from_the_chunk_store(auth, tmp_path):
    from src.core.chunk_store import ChunkStore
    from src.generation.answer import Completion

    path = str(tmp_path / "chunks.db")
    store = ChunkStore(path)
    store.replace_document(
        "finance/expenses.md",
        [Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "expense reimbursement")],
    )
    store.close()

    class Provider:
        def generate(self, _prompt):
            return Completion(model_reply("finance/expenses.md#000", answer="Submit a receipt."))

    client = TestClient(create_app(db_path=path, client_factory=Provider, auth=auth))
    response = client.post("/ask", json={"question": "reimbursement"}, headers=login(client, "alice"))

    assert response.status_code == 200
    assert response.json()["citations"] == ["finance/expenses.md#000"]



@pytest.fixture(autouse=True)
def query_events(monkeypatch):
    events = []

    class CapturingLogger:
        def record(self, **event):
            events.append(event)

        def record_sign_in(self, **_event):
            pass

        def wait_until_stored(self):
            pass

        def close(self):
            pass

    # API tests must never write production logs into the repository.
    monkeypatch.setattr("src.api.app.QueryLogger", lambda **_kwargs: CapturingLogger())
    return events


def test_unanswered_query_logs_only_permitted_results(client, query_events):
    response = client.post("/ask", json={"question": "reimbursement"}, headers=login(client, "bob"))

    assert response.status_code == 200
    event, = query_events
    assert event["role"] == "new_hire"
    assert event["retrieved"] == []
    assert event["citations"] == []
    assert event["status"] == "not_found"
    assert event["latency_ms"] >= 0


def test_provider_failure_is_logged_without_fabricated_tokens(client, query_events):
    response = client.post("/ask", json={"question": "reimbursement"}, headers=login(client, "alice"))

    assert response.status_code == 503
    event, = query_events
    assert event["status"] == "unavailable"
    assert event["retrieved"][0][0] == "finance/expenses.md#000"
    assert event["prompt_tokens"] is None
    assert event["completion_tokens"] is None



def test_real_query_log_is_flushed_when_app_stops(auth, tmp_path, monkeypatch):
    import json

    from src.core.query_log import QueryLogger

    path = tmp_path / "queries.jsonl"
    monkeypatch.setattr("src.api.app.QueryLogger", QueryLogger)
    monkeypatch.setenv("QUERY_LOG_PATH", str(path))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    chunks = [Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "expense reimbursement")]
    app = create_app(chunks=chunks, client_factory=UnavailableProvider, auth=auth)

    # A restarted app must create a fresh writer after closing the previous one.
    for _ in range(2):
        with TestClient(app) as client:
            response = client.post(
                "/ask", json={"question": "reimbursement"}, headers=login(client, "bob")
            )
            assert response.status_code == 200

    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [event["event"] for event in events] == ["sign_in", "question"] * 2
    events = [event for event in events if event["event"] == "question"]
    assert all(event["role"] == "new_hire" and not event["retrieved"] for event in events)
    assert all("question" not in event and "answer" not in event for event in events)


def test_query_log_failure_returns_service_unavailable(client, monkeypatch):
    class FailingLogger:
        def record(self, **_event):
            raise RuntimeError("private log details")

        def record_sign_in(self, **_event):
            pass

        def wait_until_stored(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("src.api.app.QueryLogger", lambda **_kwargs: FailingLogger())
    response = client.post("/ask", json={"question": "reimbursement"}, headers=login(client, "bob"))

    assert response.status_code == 503
    assert response.json() == {"detail": "service unavailable"}



def test_successful_query_logs_scores_citations_and_token_counts(auth, query_events):
    from src.generation.answer import Completion

    class Provider:
        def generate(self, _prompt):
            return Completion(
                model_reply("finance/expenses.md#000", answer="Submit a receipt."),
                prompt_tokens=12, completion_tokens=5,
            )

    chunks = [Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "expense reimbursement")]
    client = TestClient(create_app(chunks=chunks, client_factory=Provider, auth=auth))

    response = client.post("/ask", json={"question": "reimbursement"}, headers=login(client, "alice"))

    assert response.status_code == 200
    event, = query_events
    assert event["status"] == "found"
    assert event["retrieved"][0][0] == "finance/expenses.md#000"
    assert event["retrieved"][0][1] > 0
    assert event["citations"] == ["finance/expenses.md#000"]
    assert (event["prompt_tokens"], event["completion_tokens"]) == (12, 5)


def test_the_api_serves_again_once_the_query_log_recovers(auth, tmp_path, monkeypatch):
    """One transient log-write failure must not end the service for the process's lifetime.

    This is the whole defect at the level a user feels it. The answer is already computed
    and paid for when record_query runs, so a log failure discards a working answer; that
    is the intended fail-closed policy. What is not intended is that it never comes back.
    """
    import time

    from src.generation.answer import Completion

    class Provider:
        def generate(self, _prompt):
            return Completion(
                model_reply("finance/expenses.md#000", answer="Claim it in the portal."),
                prompt_tokens=10,
                completion_tokens=5,
            )

    chunks = [
        Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "expense reimbursement")
    ]
    # A real logger writing to a real file, with only the handler's write made controllable,
    # so the recovery under test is the logger's own and not the test's.
    created = []
    real_logger_class = QueryLogger

    def make_logger(**kwargs):
        logger = real_logger_class(path=tmp_path / "queries.jsonl", retry_delay=0.01)
        created.append(logger)
        return logger

    monkeypatch.setattr("src.api.app.QueryLogger", make_logger)
    client = TestClient(create_app(chunks=chunks, client_factory=Provider, auth=auth))
    headers = login(client, "alice")

    assert client.post("/ask", json={"question": "reimbursement"}, headers=headers).status_code == 200
    logger, = created
    handler = logger._handler

    # The disk fails. The in-flight event is accepted, then the write behind it raises.
    real_handle = handler.handle
    handler.handle = lambda _record: (_ for _ in ()).throw(OSError("disk full"))
    client.post("/ask", json={"question": "reimbursement"}, headers=headers)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not logger._failed:
        time.sleep(0.005)
    assert logger._failed, "the write failure should have been observed"

    # While it is broken, the service refuses rather than serving an unlogged answer.
    assert client.post("/ask", json={"question": "reimbursement"}, headers=headers).status_code == 503

    # The disk is repaired. Nothing is restarted.
    handler.handle = real_handle

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and logger._failed:
        time.sleep(0.005)
    response = client.post("/ask", json={"question": "reimbursement"}, headers=headers)

    assert response.status_code == 200, "the service must recover without a restart"
    assert response.json()["citations"] == ["finance/expenses.md#000"]


def _store_with_one_chunk(path):
    """Build a real database on disk, because the defect is about the file, not a stub."""
    store = ChunkStore(str(path))
    store.replace_document(
        "finance/expenses.md",
        [Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "expense reimbursement policy")],
    )
    store.close()


def test_health_reports_unavailable_after_the_database_disappears(auth, tmp_path):
    database = tmp_path / "chunks.db"
    _store_with_one_chunk(database)
    client = TestClient(create_app(db_path=str(database), auth=auth))

    assert client.get("/health").json() == {"status": "ok"}
    database.unlink()

    # The loaded index outlives the file for a while, so health must check the store itself.
    # A health check that cannot fail is worse than none: an orchestrator never restarts on it.
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


def test_health_reports_ok_again_once_the_database_returns(auth, tmp_path):
    database = tmp_path / "chunks.db"
    _store_with_one_chunk(database)
    client = TestClient(create_app(db_path=str(database), auth=auth))
    assert client.get("/health").json() == {"status": "ok"}

    database.unlink()
    assert client.get("/health").status_code == 503
    _store_with_one_chunk(database)

    # Guards against fixing this with a one-way flag, which would trade a check that can
    # never fail for one that can never recover.
    assert client.get("/health").json() == {"status": "ok"}


def test_health_reports_unavailable_when_the_database_is_corrupt(auth, tmp_path):
    database = tmp_path / "chunks.db"
    _store_with_one_chunk(database)
    client = TestClient(create_app(db_path=str(database), auth=auth))
    assert client.get("/health").json() == {"status": "ok"}

    # SQLite validates lazily, so a damaged file still opens: only a read finds the damage.
    # A check that merely asks whether the path exists would call this healthy.
    database.write_bytes(b"this is not a database")

    assert client.get("/health").status_code == 503


def test_ask_keeps_serving_from_the_warm_index_when_the_database_disappears(auth, tmp_path):
    from src.generation.answer import Completion

    class Provider:
        def generate(self, _prompt):
            return Completion(model_reply("finance/expenses.md#000", answer="Submit a receipt."))

    database = tmp_path / "chunks.db"
    _store_with_one_chunk(database)
    client = TestClient(create_app(db_path=str(database), auth=auth, client_factory=Provider))
    headers = login(client, "alice")
    assert client.post("/ask", json={"question": "reimbursement"}, headers=headers).status_code == 200

    database.unlink()

    # Deliberate, and the reason health and ask disagree: a brief loss, such as a file being
    # swapped, should not stop answers. It lasts under a minute, because the loaded copy may
    # hold a page that has since been withdrawn.
    response = client.post("/ask", json={"question": "reimbursement"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["citations"] == ["finance/expenses.md#000"]


def test_health_reports_unavailable_when_the_store_is_emptied(auth, tmp_path):
    database = tmp_path / "chunks.db"
    _store_with_one_chunk(database)
    client = TestClient(create_app(db_path=str(database), auth=auth))
    assert client.get("/health").json() == {"status": "ok"}

    # The file survives a bad ingest run; its rows do not. An empty store answers nothing,
    # and get_index already refuses one, so health must not call this healthy either.
    store = ChunkStore(str(database))
    try:
        store.delete_document("finance/expenses.md")
    finally:
        store.close()

    assert client.get("/health").status_code == 503


def test_health_does_not_create_the_database_it_probes(auth, tmp_path):
    database = tmp_path / "chunks.db"
    _store_with_one_chunk(database)
    client = TestClient(create_app(db_path=str(database), auth=auth))
    assert client.get("/health").json() == {"status": "ok"}
    database.unlink()

    assert client.get("/health").status_code == 503
    # ChunkStore's constructor runs CREATE TABLE IF NOT EXISTS, so probing through it would
    # build an empty database here and report that instead, hiding the loss permanently.
    # A health check must observe the system, never alter it.
    assert not database.exists()


def test_health_is_ok_for_a_supplied_corpus_with_no_database_on_disk(auth, tmp_path):
    client = TestClient(
        create_app(
            chunks=[Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "expenses")],
            db_path=str(tmp_path / "there-is-no-such-file.db"),
            auth=auth,
        )
    )

    # The corpus came from memory, so no file backs it and none can be lost. Without this,
    # the guarantee depends on whether the machine running the tests happens to have a
    # data/chunks.db, which is untracked and present on some machines only.
    assert client.get("/health").json() == {"status": "ok"}


def test_a_deleted_document_stops_being_served_without_a_restart(auth, tmp_path):
    import time

    from src.generation.answer import Completion

    class Provider:
        def generate(self, _prompt):
            return Completion(model_reply("finance/expenses.md#000", answer="Submit a receipt."))

    database = tmp_path / "chunks.db"
    _store_with_one_chunk(database)
    store = ChunkStore(str(database))
    store.replace_document(
        "finance/other.md", [Chunk("finance/other.md#000", "finance/other.md", "finance", "payroll")]
    )
    store.close()
    clock = [1000.0]
    app = create_app(db_path=str(database), auth=auth, client_factory=Provider, clock=lambda: clock[0])
    client = TestClient(app)
    headers = login(client, "alice")
    ask = lambda: client.post("/ask", json={"question": "reimbursement"}, headers=headers).json()
    assert ask()["found"] is True

    store = ChunkStore(str(database))
    store.delete_document("finance/expenses.md")
    store.close()
    clock[0] += 60

    assert ask()["found"] is False


def test_answers_stop_when_the_store_cannot_be_confirmed_in_time(auth, tmp_path):
    database = tmp_path / "chunks.db"
    _store_with_one_chunk(database)
    clock = [1000.0]
    client = TestClient(create_app(db_path=str(database), auth=auth, clock=lambda: clock[0]))
    assert client.get("/health").status_code == 200
    database.unlink()
    clock[0] += 60

    # A page may have been withdrawn since the last look, so an old copy must not answer.
    response = client.post("/ask", json={"question": "reimbursement"}, headers=login(client, "alice"))
    assert response.status_code == 503
    assert response.json() == {"detail": "service unavailable"}
