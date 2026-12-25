"""The audit log must not fail unseen, and verify-log must not promise more than it can check.

FR-18. A log that cannot be written stops every sign-in and question on purpose. So whoever runs
the service must hear about it, and one bad record must not cause it.
"""

import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core import query_log
from src.core.query_log import QueryLogger, log_files, verify_log
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from tests.hashes import hashed

SECRET = "test-only-signing-secret-at-least-32-bytes"
CHUNK = "company/a.md#000"
REPLY = json.dumps({"answered": True, "answer": "Use the form.", "citations": [CHUNK]})


@pytest.fixture
def path(tmp_path, monkeypatch):
    log = tmp_path / "zebra-folder" / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(log))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    return log


@pytest.fixture
def client(path):
    class Provider:
        def generate(self, _prompt):
            return Completion(REPLY, 4, 2)

    app = create_app(
        chunks=[Chunk(CHUNK, "company/a.md", "general", "holiday form")],
        auth=TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")}),
        client_factory=Provider,
    )
    # Like a real server: a crash becomes an answer with status 500, not an error here.
    with TestClient(app, raise_server_exceptions=False) as running:
        yield running


def sign_in(client):
    return client.post("/auth/login", json={"username": "alice", "password": "test-password"})


def wait_until(ready):
    end = time.monotonic() + 5
    while not ready():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


def write(path, count=3):
    logger = QueryLogger(path)
    for number in range(count):
        logger.record_sign_in(user=f"user{number}", status="success", request_id="1")
    logger.close()


# --- the health check ---


@pytest.fixture
def disk(monkeypatch):
    """A disk that can be made to fail."""
    class Disk:
        full = False

    write_one = query_log._QueryFileHandler.emit

    def emit(handler, record):
        if Disk.full:
            raise OSError(28, "No space left", "zebra-folder")
        write_one(handler, record)

    monkeypatch.setattr(query_log._QueryFileHandler, "emit", emit)
    return Disk


def test_the_service_is_not_ready_while_the_log_cannot_be_written(client, disk):
    assert client.get("/health/ready").status_code == 200
    disk.full = True
    sign_in(client)  # The write that finds out. It happens a moment after the reply.

    wait_until(lambda: client.get("/health/ready").status_code == 503)

    # Every sign-in is refused now, so "ok" would be wrong.
    assert sign_in(client).status_code == 503
    for address in ("/health", "/health/ready"):
        response = client.get(address)
        assert (response.status_code, response.json()) == (503, {"status": "unavailable"})
    # A restart cannot repair a disk, so the check that causes restarts stays good.
    assert client.get("/health/live").status_code == 200


def test_the_service_is_ready_again_by_itself_when_the_disk_works(client, disk, path):
    disk.full = True
    sign_in(client)
    wait_until(lambda: client.get("/health/ready").status_code == 503)

    # No request but the health check arrives, because a proxy sends none to this service now.
    disk.full = False

    wait_until(lambda: client.get("/health/ready").status_code == 200)
    assert sign_in(client).status_code == 200


def test_a_health_check_adds_nothing_to_the_log(client, path):
    for address in ("/health", "/health/ready", "/health/live"):
        client.get(address)

    assert path.read_bytes() == b""


# --- one record that cannot be written ---


def question(**changes):
    return dict(role="hr", retrieved=[], citations=[], latency_ms=1.0, status="found") | changes


BAD = {
    "not a number": {"retrieved": [(CHUNK, float("nan"))]},
    "endless": {"latency_ms": float("inf")},
    "another type": {"retrieved": [(CHUNK, object())]},
    "in a list": {"citations": [{1, 2}]},
}


@pytest.mark.parametrize("bad", BAD.values(), ids=BAD)
def test_a_record_that_cannot_be_written_is_refused_alone(path, bad):
    logger = QueryLogger(path, retry_delay=0.01)
    try:
        # Refused where it was made: its answer must not be shown without a record.
        with pytest.raises(RuntimeError) as refused:
            logger.record(**question(**bad))
        assert refused.value.__cause__ is None and refused.value.__suppress_context__
        time.sleep(0.1)  # Time for a writer that would stumble over it.
        logger.record(**question(role="finance"))
    finally:
        logger.close()

    row, = path.read_text(encoding="utf-8").splitlines()
    assert json.loads(row)["role"] == "finance"
    assert verify_log(log_files(path)) == (1, None)


def test_a_record_cannot_change_after_it_was_accepted(path):
    # The caller may go on using its list while the writer is still busy.
    citations = ["company/a.md#000"]
    logger = QueryLogger(path)
    go_on = logger._handler.lock
    go_on.acquire()  # The writer needs this lock, so it waits.
    try:
        logger.record_sign_in(user="alice", status="success", request_id="1")
        event = question(citations=citations, retrieved=[(CHUNK, 1.0)])
        logger.record(**event)
        citations.append("finance/z.md#000")
    finally:
        go_on.release()
        logger.close()

    assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["citations"] == [CHUNK]


def test_one_bad_score_does_not_stop_the_service(client, monkeypatch):
    headers = {"Authorization": f"Bearer {sign_in(client).json()['token']}"}

    def ask():
        return client.post("/ask", json={"question": "holiday"}, headers=headers)

    with monkeypatch.context() as patch:
        patch.setattr(BM25Index, "search", lambda *_args: [(CHUNK, float("nan"))])
        response = ask()
        assert (response.status_code, response.json()) == (503, {"detail": "service unavailable"})
    time.sleep(0.1)

    assert ask().status_code == 200
    assert client.get("/health/ready").status_code == 200


# --- what verify-log says ---


def verify(path, capsys):
    code = cli.main(["verify-log", str(path)])
    shown = capsys.readouterr()
    return code, shown.out, shown.err


def test_a_good_log_is_not_called_complete(path, capsys):
    write(path)

    code, out, _err = verify(path, capsys)

    assert code == 0
    assert "3 records" in out
    # An administrator reads this one message, so the limits must be in it.
    assert "cannot show" in out
    assert "last record" in out and "beginning" in out and "end" in out


def test_the_time_of_the_first_and_last_record_is_shown(path, capsys):
    # Three days, the last one written with another time zone.
    days = ["2026-01-01T08:00:00+00:00", "2026-01-02T09:00:00+00:00", "2026-01-03T15:30:00+05:00"]
    path.parent.mkdir()
    previous, rows = None, []
    for day in days:
        rows.append(json.dumps({"timestamp": day, "previous": previous}))
        previous = hashlib.sha256(rows[-1].encode()).hexdigest()
    path.write_bytes("\n".join(rows).encode() + b"\n")

    code, out, _err = verify(path, capsys)

    assert code == 0
    # Records cut off at the end leave no trace in the chain, but the last time is then too old.
    assert "first record 2026-01-01T08:00:00 UTC" in out
    assert "last record 2026-01-03T10:30:00 UTC" in out
    assert "2026-01-02" not in out


def test_an_empty_log_is_not_called_good(path, capsys):
    path.parent.mkdir()
    path.write_bytes(b"")

    code, out, err = verify(path, capsys)

    assert (code, out) == (1, "")
    assert "no records" in err


def test_a_missing_newest_file_is_reported(path, capsys):
    # The daily change makes a new file at once, so the current one is always there.
    write(path)
    path.rename(path.with_name(path.name + ".2026-01-01"))

    code, out, err = verify(path, capsys)

    assert (code, out) == (1, "")
    assert "queries.jsonl is missing" in err


def test_an_empty_new_file_beside_an_older_one_is_normal(path, capsys):
    # This is how the log looks between midnight and the first request.
    write(path)
    path.rename(path.with_name(path.name + ".2026-01-01"))
    path.write_bytes(b"")

    code, out, _err = verify(path, capsys)

    assert code == 0
    assert "3 records" in out


def test_a_copy_beside_the_log_is_not_part_of_it(path, capsys):
    write(path)
    for name in (".bak", ".2026-01-01.gz", ".2026-01-01-copy"):
        path.with_name(path.name + name).write_text("not a log\n", encoding="utf-8")

    assert verify(path, capsys)[0] == 0


def test_a_copy_beside_the_log_does_not_break_the_chain(path):
    # The newest line is looked up the same way when the service starts.
    write(path)
    path.rename(path.with_name(path.name + ".2026-01-01"))
    path.with_name(path.name + ".bak").write_text("not a log\n", encoding="utf-8")
    write(path)

    assert verify_log(log_files(path)) == (6, None)


@pytest.mark.parametrize("line", ["[" * 100_000, '{"a":' * 100_000], ids=["lists", "objects"])
def test_a_deeply_nested_line_is_reported_and_does_not_crash(path, capsys, line):
    write(path)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")

    code, out, err = verify(path, capsys)

    assert (code, out) == (1, "")
    assert "line 4 is not a valid record" in err


@pytest.mark.parametrize("value", ["\x1b[2Jgone", 5, None, ["x"], "x" * 500])
def test_a_forged_time_does_not_reach_the_screen(path, capsys, value):
    # Anyone who can write the file chooses this text, and a terminal obeys some characters.
    path.parent.mkdir()
    path.write_text(json.dumps({"timestamp": value, "event": "sign_in"}) + "\n", encoding="utf-8")

    code, out, err = verify(path, capsys)

    assert code == 0
    assert "\x1b" not in out + err and "gone" not in out and "x" * 100 not in out
    assert "unknown" in out
