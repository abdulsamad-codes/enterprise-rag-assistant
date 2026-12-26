"""The service refuses to work when the audit log cannot take a record (FR-18).

Two guards do this:
- When more records wait than may wait, the next one is refused. Dropping it in silence would
  hand out an answer that no record shows.
- When a write fails, the error reaches the writer, which then refuses new records. Python's own
  handler prints the record instead, and it may hold a question.

Nothing here depends on the speed of the computer: the writer is held until a test lets it go.
"""

import json
import time
from threading import Event

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core import query_log
from src.core.query_log import QueryLogger, verify_log
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed

SECRET = "test-only-signing-secret-at-least-32-bytes"
CHUNK = "company/a.md#000"
ANSWER = "Use the zebra form."
REPLY = json.dumps({"answered": True, "answer": ANSWER, "citations": [CHUNK]})
QUESTION = "zebra holiday form"
# Seconds. Only reached when something is broken.
LONG = 10


@pytest.fixture
def path(tmp_path, monkeypatch):
    log = tmp_path / "logs" / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(log))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    return log


@pytest.fixture
def loggers(monkeypatch):
    """Every audit log that is opened, so a test can look inside the one of the service."""
    made, start = [], QueryLogger.__init__

    def remember(self, *args, **options):
        start(self, *args, **options)
        made.append(self)

    monkeypatch.setattr(QueryLogger, "__init__", remember)
    return made


@pytest.fixture
def auth():
    return TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")})


@pytest.fixture
def app(path, loggers, auth):
    class Provider:
        def generate(self, _prompt):
            return Completion(REPLY, 4, 2)

    return create_app(
        chunks=[Chunk(CHUNK, "company/a.md", "general", "zebra holiday form")],
        auth=auth,
        client_factory=Provider,
    )


def sign_in(client):
    return client.post(
        "/auth/login", json={"username": "alice", "password": "test-password"}
    )


def ask(client, token):
    return client.post(
        "/ask",
        json={"question": QUESTION},
        headers={"Authorization": f"Bearer {token}"},
    )


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="ascii").splitlines()]


# --- more records than the writer can keep up with ---


class Held:
    """A disk that takes a record only after go is set."""

    def __init__(self):
        self.reached, self.go = Event(), Event()


@pytest.fixture
def held(monkeypatch):
    disk, write_one = Held(), query_log._QueryFileHandler.emit

    def emit(handler, record):
        disk.reached.set()
        assert disk.go.wait(LONG)
        write_one(handler, record)

    monkeypatch.setattr(query_log._QueryFileHandler, "emit", emit)
    yield disk
    disk.go.set()  # So a failing test leaves no writer behind.


def fill(logger, held):
    """Send records until as many wait as may wait. Returns how many the log has accepted."""
    logger.record_sign_in(user="first", status="success", request_id="1")
    # The writer holds this one now, so from here on every record stays in the line.
    assert held.reached.wait(LONG)
    waiting = logger._queue.maxsize
    # Without a limit, a slow disk would fill the memory instead.
    assert 0 < waiting <= 10_000
    for _ in range(waiting - logger._queue.qsize()):
        logger.record_sign_in(user="waiting", status="success", request_id="1")
    return waiting + 1


def one_question(logger):
    logger.record(role="hr", retrieved=[], citations=[], latency_ms=1, status="found")


def one_sign_in(logger):
    logger.record_sign_in(user="refused", status="success", request_id="1")


def one_sign_out(logger):
    logger.record_sign_out(user="refused", request_id="1")


@pytest.mark.parametrize("send", [one_question, one_sign_in, one_sign_out])
def test_a_record_that_finds_no_room_is_refused(path, held, send):
    logger = QueryLogger(path)
    accepted = fill(logger, held)

    with pytest.raises(RuntimeError):
        send(logger)

    held.go.set()
    logger.close(LONG)
    # What was accepted is there and what was refused is not, so the refusal told the truth.
    assert len(rows(path)) == accepted
    assert verify_log([path]) == (accepted, None)


def test_the_log_takes_records_again_when_there_is_room(path, held):
    logger = QueryLogger(path)
    accepted = fill(logger, held)
    with pytest.raises(RuntimeError):
        one_sign_out(logger)

    held.go.set()
    end = time.monotonic() + LONG
    while not logger._queue.empty():
        assert time.monotonic() < end, "the waiting records were not written"
        time.sleep(0.01)
    one_sign_out(logger)

    logger.close(LONG)
    assert [row["event"] for row in rows(path)[accepted:]] == ["sign_out"]


def test_nobody_gets_a_token_or_an_answer_while_there_is_no_room(app, loggers, held):
    held.go.set()
    with TestClient(app, raise_server_exceptions=False) as client:
        token = sign_in(client).json()["token"]
        held.reached.clear()
        held.go.clear()
        fill(loggers[-1], held)

        refused = [sign_in(client), ask(client, token)]

        held.go.set()
        assert [reply.status_code for reply in refused] == [503, 503]
        assert not any(
            "token" in reply.json() or ANSWER in reply.text for reply in refused
        )


# --- a write that fails ---


class Broken:
    """A file on a disk that is full."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, _data):
        raise OSError(28, "No space left on device")

    def __getattr__(self, name):
        return getattr(self._stream, name)


@pytest.fixture
def full_disk(monkeypatch):
    open_file = query_log._QueryFileHandler._open
    monkeypatch.setattr(
        query_log._QueryFileHandler, "_open", lambda handler: Broken(open_file(handler))
    )


@pytest.fixture
def failed(monkeypatch):
    """Set when the log refuses new records because a write failed."""
    noticed, write_one, failures = Event(), QueryLogger._emit, []

    def emit(logger, event):
        written = write_one(logger, event)
        if not written:
            failures.append(event)
        if len(failures) > 1:
            # The writer tries again only after it has told the log to refuse, so the second
            # failure, unlike the first, shows that this has happened.
            noticed.set()
        return written

    monkeypatch.setattr(QueryLogger, "_emit", emit)
    return noticed


def test_a_failed_write_is_noticed_and_never_printed(path, full_disk, failed, capfd):
    logger = QueryLogger(path, content_logging=True)
    logger.record(
        role="hr",
        retrieved=[],
        citations=[],
        latency_ms=1,
        status="found",
        question="how much does the zebra earn",
        answer="five zebras",
    )

    assert failed.wait(LONG), "the writer believes that the record was written"
    logger.close(LONG)
    # Not even without the text: a server's output is read by more people than the audit log.
    assert capfd.readouterr() == ("", "")
    assert path.read_bytes() == b""


def test_nobody_gets_a_token_or_an_answer_after_a_failed_write(app, auth, full_disk, failed):
    token = auth.issue("alice", "new_hire")
    with TestClient(app, raise_server_exceptions=False) as client:
        # The first one is refused too: its record is the one that cannot be written.
        refused = [sign_in(client)]
        assert failed.wait(LONG)

        refused += [sign_in(client), ask(client, token)]

        assert [reply.status_code for reply in refused] == [503, 503, 503]
        assert not any(
            "token" in reply.json() or ANSWER in reply.text for reply in refused
        )
