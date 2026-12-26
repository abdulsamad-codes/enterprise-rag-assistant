"""Three things that the audit log must do besides being written (FR-18).

1. A reply leaves only when its record is on the disk. A record that is only in the memory of
   the service is lost when the service is killed, and the person keeps the token or answer.
2. verify-log prints a note about the newest record. Whoever can write the files can rebuild the
   whole chain, but not a note that is kept on another computer.
3. Requests with a missing, wrong or ended token are recorded, without filling the disk.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import timedelta
from threading import Event

import pytest
from fastapi import HTTPException

from src import cli
from src.api.auth import TokenAuth
from src.api.records import Records
from src.core import query_log
from src.core.query_log import QueryLogger, verify_log
from src.generation.provider_client import DEFAULT_TIMEOUT
from tests.test_anonymous_floods import FLOOD, MOST_LINES
from tests.test_audit_log_lock import PATIENCE, ROOT, child_settings, wait_until
from tests.test_company_sign_in import (  # noqa: F401  (the fixtures are used by name)
    app, auth, browser, clock, come_back, events, log, provider, redeem, ticket_of,
)

# Seconds in which something that must not happen would have happened.
SHORT = 0.3
QUESTION = {"question": "holiday"}
REFUSED = {"detail": "invalid or expired token"}


def sign_in(client):
    return client.post("/auth/login", json={"username": "alice", "password": "test-password"})


def bearer(token):
    return {} if token is None else {"Authorization": f"Bearer {token}"}


def ask(client, token):
    return client.post("/ask", json=QUESTION, headers=bearer(token))


def log_out(client, token):
    return client.post("/auth/logout", headers=bearer(token))


# --- 1. the reply waits for the disk ---

# A disk that needs a moment for each line. The process dies as soon as the record is accepted.
KILLED = """
import os, sys, time
from src.api.records import Asker, Records
from src.core import query_log
write_one = query_log._QueryFileHandler.emit
def slowly(handler, record):
    time.sleep(0.5)
    write_one(handler, record)
query_log._QueryFileHandler.emit = slowly
records = Records(lambda: query_log.QueryLogger(sys.argv[1]))
{use}
os._exit(9)
"""


@pytest.mark.parametrize("use, event", [
    ('records.sign_in("ali", "success", "1")', "sign_in"),
    ('records.sign_out("ali", "1")', "sign_out"),
    ('records.access_ended("admin", "ali", 1, 0, "1")', "access_ended"),
    ('records.query(Asker("ali", "hr", "1"), "q", [], None, "not_found", 0.0)', None),
])
def test_a_killed_service_keeps_every_record_it_accepted(tmp_path, use, event):
    path = tmp_path / "queries.jsonl"
    done = subprocess.run(
        [sys.executable, "-c", KILLED.replace("{use}", use), str(path)], cwd=ROOT,
        env=child_settings(), capture_output=True, text=True, timeout=PATIENCE,
    )
    assert done.returncode == 9, done.stderr
    rows = events(path)
    assert len(rows) == 1
    if event:
        assert rows[0]["event"] == event


class Disk:
    """Stands in for os.fsync, which returns when the system has the data on the disk."""

    def __init__(self):
        self.reached, self.go, self.failures = Event(), Event(), 0

    def fsync(self, _number):
        self.reached.set()
        if self.failures:
            self.failures -= 1
            raise OSError(5, "Input/output error")
        assert self.go.wait(PATIENCE)


@pytest.fixture
def disk(monkeypatch):
    found = Disk()
    found.go.set()
    monkeypatch.setattr(os, "fsync", found.fsync)
    yield found
    found.go.set()  # So a failing test leaves no writer behind.


@pytest.mark.parametrize("send", [sign_in, ask], ids=["sign-in", "question"])
def test_no_reply_leaves_before_its_record_is_on_the_disk(app, disk, send):
    replies = []
    with browser(app) as client:
        token = sign_in(client).json()["token"]
        disk.reached.clear()
        disk.go.clear()
        arguments = (client,) if send is sign_in else (client, token)
        waiting = threading.Thread(target=lambda: replies.append(send(*arguments)))
        waiting.start()
        stored = disk.reached.wait(2)
        waiting.join(SHORT)
        early = list(replies)
        # One person's slow record must not make the whole service look dead.
        alive = client.get("/health/live").status_code
        disk.go.set()
        waiting.join(PATIENCE)

    assert stored, "the record was never stored on the disk"
    assert early == []
    assert alive == 200
    assert replies[0].status_code == 200


def test_the_model_and_the_disk_together_fit_into_one_request():
    # NFR-01: every request ends within 10 seconds, and a question may need both to the full.
    assert query_log.STORE_SECONDS <= 1.5
    assert DEFAULT_TIMEOUT + query_log.STORE_SECONDS < 10


def test_a_request_waits_for_the_disk_only_once(app, auth, disk, monkeypatch):
    # A ticket whose access ends in between writes two records: a success, then the refusal.
    issue = auth.issue

    def access_ends_first(*arguments):
        auth.end_access("oidc:user-1")
        disk.go.clear()  # From here on the disk stores nothing.
        return issue(*arguments)

    monkeypatch.setattr(auth, "issue", access_ends_first)
    with browser(app) as client:
        reply = redeem(client, auth.issue_ticket("user-1", "finance"))
        disk.go.set()
    # Nobody was given anything, so the refusal need not wait. 503 would mean that it did.
    assert reply.status_code == 401


def test_a_disk_that_never_finishes_means_no_token(app, disk, monkeypatch):
    monkeypatch.setattr(query_log, "STORE_SECONDS", SHORT, raising=False)
    with browser(app) as client:
        disk.go.clear()
        started = time.monotonic()
        reply = sign_in(client)
        waited = time.monotonic() - started
        disk.go.set()
    assert reply.status_code == 503
    # The disk holds on for PATIENCE seconds. Nobody may have to wait that long.
    assert waited < PATIENCE / 2
    assert "token" not in reply.json()


def test_a_failed_store_is_refused_and_the_log_recovers(tmp_path, disk):
    path = tmp_path / "queries.jsonl"
    logger = QueryLogger(path, retry_delay=0.05)
    records = Records(lambda: logger)
    disk.failures = 1
    try:
        with pytest.raises(HTTPException) as refused:
            records.sign_in("ali", "success", "1")
        assert refused.value.status_code == 503
        wait_until(logger.is_working)
        records.sign_in("bilal", "success", "2")
    finally:
        records.close()
    # The line was whole when storing it failed. It must not be there twice.
    assert [row["user"] for row in events(path)] == ["ali", "bilal"]
    assert verify_log([path]) == (2, None)


def test_people_who_come_together_share_one_store(tmp_path, monkeypatch):
    # Hundreds sign in at nine. One store for each would take longer than a request may wait.
    reached, go, stores = Event(), Event(), []

    def fsync(_number):
        stores.append(1)
        reached.set()
        assert go.wait(PATIENCE)

    monkeypatch.setattr(os, "fsync", fsync)
    path = tmp_path / "queries.jsonl"
    logger = QueryLogger(path)
    try:
        logger.record_sign_in(user="first", status="success", request_id="1")
        assert reached.wait(PATIENCE)
        for number in range(300):
            logger.record_sign_in(user=f"user{number}", status="success", request_id="1")
        go.set()
        logger.wait_until_stored()
        assert len(stores) <= 5
    finally:
        go.set()
        logger.close()
    assert [row["user"] for row in events(path)] == ["first", *(f"user{n}" for n in range(300))]
    assert verify_log([path]) == (301, None)


def test_a_failed_write_loses_nothing_when_others_already_wait(tmp_path, monkeypatch):
    reached, go, write_one, tries = Event(), Event(), query_log._QueryFileHandler.emit, []

    def emit(handler, record):
        tries.append(record)
        if len(tries) == 1:
            reached.set()
            assert go.wait(PATIENCE)
            raise OSError(28, "No space left on device")
        write_one(handler, record)

    monkeypatch.setattr(query_log._QueryFileHandler, "emit", emit)
    path = tmp_path / "queries.jsonl"
    logger = QueryLogger(path, retry_delay=0.05)
    try:
        logger.record_sign_in(user="ali", status="success", request_id="1")
        assert reached.wait(PATIENCE)
        for user in ("bilal", "sara"):
            logger.record_sign_in(user=user, status="success", request_id="1")
        go.set()
        wait_until(lambda: len(events(path)) >= 2 and logger.is_working() and logger._queue.empty())
    finally:
        go.set()
        logger.close()
    assert [row["user"] for row in events(path)] == ["ali", "bilal", "sara"]
    assert verify_log([path]) == (3, None)


# --- 2. a note that is kept elsewhere ---


@pytest.fixture
def written(tmp_path):
    """A log with five records."""
    path = tmp_path / "queries.jsonl"
    add(path, 5)
    return path


def add(path, count):
    logger = QueryLogger(path)
    for number in range(count):
        logger.record_sign_in(user=f"user{number}", status="success", request_id="r")
    logger.close()


def verify(capsys, path, note=None):
    """Run the command. Returns its exit code, its output and its error line."""
    code = cli.main(["verify-log", str(path), *(["--note", note] if note else [])])
    return code, *capsys.readouterr()


def note_from(capsys, path):
    code, out, _ = verify(capsys, path)
    assert code == 0
    notes = re.findall(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ-[0-9a-f]{64}$", out, re.MULTILINE)
    assert len(notes) == 1, "verify-log printed no note to keep"
    return notes[0]


def rebuild(path, change):
    """Change the records and make a new, unbroken chain, as an attacker with the files can."""
    lines = []
    for row in change(events(path)):
        if lines:
            row["previous"] = hashlib.sha256(lines[-1]).hexdigest()
        lines.append(json.dumps(row).encode("ascii"))
    path.write_bytes(b"".join(line + b"\n" for line in lines))


def rename_a_user(rows):
    rows[1]["user"] = "somebody-else"
    return rows


def rename_the_last_user(rows):
    rows[-1]["user"] = "somebody-else"
    return rows


def test_the_note_fits_as_long_as_the_log_only_grows(written, capsys):
    note = note_from(capsys, written)
    assert verify(capsys, written, note)[0] == 0
    add(written, 2)
    assert verify(capsys, written, note)[0] == 0
    # The daily change moves the record into an older file.
    written.rename(written.with_name(written.name + ".2026-01-01"))
    add(written, 1)
    assert verify(capsys, written, note)[0] == 0


@pytest.mark.parametrize("change", [
    pytest.param(rename_a_user, id="a changed record and a new chain"),
    pytest.param(rename_the_last_user, id="a changed last record"),
    pytest.param(lambda rows: rows[:-2], id="the end is cut off"),
])
def test_the_note_shows_what_the_chain_cannot(written, capsys, change):
    note = note_from(capsys, written)
    rebuild(written, change)
    # Without the note nothing looks wrong. That is the gap.
    assert verify(capsys, written)[0] == 0

    code, out, error = verify(capsys, written, note)
    assert code == 1
    assert "note" in error and "begins after" not in error
    assert "unbroken" not in out


def test_a_note_from_before_the_first_record_is_not_called_tampering(written, capsys):
    note = "2020-01-01T00:00:00Z-" + "0" * 64
    code, _, error = verify(capsys, written, note)
    # Not a success either: somebody may have removed the older files.
    assert code == 1
    assert "begins after your note" in error


@pytest.mark.parametrize("note", ["zebra", "0" * 64, "2026-01-01T00:00:00Z-" + "0" * 63])
def test_something_that_is_no_note_is_refused(written, capsys, note):
    code, out, error = verify(capsys, written, note)
    assert (code, out) == (2, "")
    assert "--note" in error and note not in error


# --- 3. refused tokens ---


@pytest.fixture
def forged():
    """A token for a company user, signed with another secret."""
    other = TokenAuth("another-secret-that-is-at-least-32-bytes", {}, company_sign_in=True)
    return other.issue("the-boss", "finance")


def company_token(client, provider):
    return redeem(client, ticket_of(come_back(client, provider))).json()["token"]


def refused_tokens(log):
    return [row for row in events(log) if row.get("method") == "token"]


@pytest.mark.parametrize("send", [ask, log_out], ids=["question", "sign-out"])
@pytest.mark.parametrize("kind", ["no_token", "invalid_token", "forged", "expired_token", "ended_token"])
def test_a_refused_token_is_recorded(app, auth, provider, clock, forged, log, send, kind):
    with browser(app) as client:
        token = company_token(client, provider)
        if kind == "expired_token":
            # The token library looks at the real time, so the token must really be old.
            clock.now -= timedelta(hours=9)
            token = auth.issue("user-1", "finance")
        elif kind == "ended_token":
            assert log_out(client, token).status_code == 204
        else:
            token = {"no_token": None, "invalid_token": "zebra", "forged": forged}[kind]
        reply = send(client, token)

    # The caller never learns which of them it was.
    assert (reply.status_code, reply.json()) == (401, REFUSED)
    row, = refused_tokens(log)
    assert (row["event"], row["status"]) == ("sign_in", "failed")
    assert row["reason"] == ("invalid_token" if kind == "forged" else kind)
    assert row["request_id"] == reply.headers["X-Request-ID"]
    # Only our own signature proves a name. Anyone can write one into a forged token.
    assert row["user"] == ("oidc:user-1" if kind == "ended_token" else None)
    text = log.read_text(encoding="utf-8")
    assert "the-boss" not in text
    assert token is None or token not in text


def test_a_page_that_asks_who_is_signed_in(app, provider, log):
    with browser(app) as client:
        token = company_token(client, provider)
        log_out(client, token)
        # Nobody has signed in yet: every first visit does this.
        assert client.get("/auth/me").status_code == 401
        assert refused_tokens(log) == []
        assert client.get("/auth/me", headers=bearer(token)).status_code == 401
    assert [row["reason"] for row in refused_tokens(log)] == ["ended_token"]


def test_good_tokens_add_no_such_line(app, provider, log):
    with browser(app) as client:
        token = company_token(client, provider)
        assert ask(client, token).status_code == 200
        assert client.get("/auth/me", headers=bearer(token)).status_code == 200
        assert log_out(client, token).status_code == 204
    assert refused_tokens(log) == []


@pytest.mark.parametrize("token, reason", [(None, "no_token"), ("zebra", "invalid_token")])
def test_a_flood_of_refused_tokens_does_not_fill_the_disk(app, log, token, reason):
    with browser(app) as client:
        assert {ask(client, token).status_code for _ in range(FLOOD)} == {401}
    rows = refused_tokens(log)
    assert 1 <= len(rows) <= MOST_LINES
    assert {row["reason"] for row in rows} == {reason}
    # The number is exact, so the size of an attack can still be seen.
    assert len(rows) + sum(row.get("not_logged", 0) for row in rows) == FLOOD


def test_a_refused_token_stays_refused_when_the_log_fails(app, log, monkeypatch):
    def fail(*_args, **_event):
        raise RuntimeError("Query log unavailable")

    with browser(app) as client:
        monkeypatch.setattr(QueryLogger, "record_sign_in", fail)
        reply = ask(client, "zebra")
    assert reply.status_code == 503
    assert "answer" not in reply.json()
