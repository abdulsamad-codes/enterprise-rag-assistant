"""One audit log file belongs to one process (docs/08-shared-state-design.md, step 3).

Two writers would both continue from the same line, and verify-log would then report
tampering that never happened. The second process and the crash are real processes here.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from importlib import import_module
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core.query_log import QueryLogger, log_files, verify_log
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.test_startup import WORKING, put

ROOT = Path(__file__).resolve().parents[1]
# Seconds. Only a test that fails waits this long.
PATIENCE = 30
SETTING = "QUERY_LOG_PATH"

# Opens the log and keeps it until its input ends. Exit code 3 means it was refused.
KEEPER = """
import sys
from src.core.query_log import QueryLogger
try:
    logger = QueryLogger(sys.argv[1])
except RuntimeError as error:
    print(error)
    sys.exit(3)
logger.record_sign_in(user="keeper", status="success", request_id="1")
sys.stdin.read()
logger.close()
"""


def part(name):
    # Read by each test, so that every test fails by itself while the name is missing.
    return getattr(import_module("src.core.query_log"), name)


def wait_until(ready):
    end = time.monotonic() + PATIENCE
    while not ready():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


def write(logger, user="alice"):
    logger.record_sign_in(user=user, status="success", request_id="1")


def users(path):
    return [json.loads(line)["user"] for file in log_files(path) for line in file.read_bytes().splitlines()]


def child_settings():
    # The folder can be another one, so Python must be told where the code is.
    return {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}


def try_to_open(path, folder=ROOT):
    """Open the log in another process, and return that process when it has ended."""
    return subprocess.run(
        [sys.executable, "-c", KEEPER, str(path)], cwd=folder, env=child_settings(),
        input="", capture_output=True, text=True, encoding="utf-8", timeout=PATIENCE,
    )


@pytest.fixture
def path(tmp_path, monkeypatch):
    log = tmp_path / "zebra-folder" / "queries.jsonl"
    log.parent.mkdir()
    monkeypatch.setenv(SETTING, str(log))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    return log


@pytest.fixture
def keeper(path):
    """Another process that has the log open and has written one record."""
    process = subprocess.Popen(
        [sys.executable, "-c", KEEPER, str(path)], cwd=ROOT, env=child_settings(),
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
    )
    try:
        wait_until(lambda: path.is_file() and path.read_bytes().endswith(b"\n"))
        yield process
    finally:
        process.kill()
        process.wait(PATIENCE)
        process.stdin.close()


# --- the interface ---


def test_the_query_logger_is_an_audit_log(path):
    logger = QueryLogger(path)
    try:
        # Checks the names of the methods. The tests below and the older ones check what they do.
        assert isinstance(logger, part("AuditLog"))
        assert not isinstance(object(), part("AuditLog"))
    finally:
        logger.close()


def test_a_closed_audit_log_refuses_records_and_may_be_closed_again(path):
    logger = QueryLogger(path)
    write(logger)
    logger.close()
    logger.close()

    with pytest.raises(RuntimeError):
        write(logger)
    assert users(path) == ["alice"]


# --- a second process ---


def test_a_second_process_is_refused_and_told_which_setting(path, keeper):
    before = path.read_bytes()

    second = try_to_open(path)

    assert second.returncode == 3, second.stderr
    assert SETTING in second.stdout
    assert "in use" in second.stdout
    # The message names the setting, never its value.
    assert "zebra-folder" not in second.stdout + second.stderr
    assert path.read_bytes() == before


def test_another_way_to_write_the_path_does_not_help(path, keeper):
    assert try_to_open("queries.jsonl", folder=path.parent).returncode == 3
    assert try_to_open(path.parent / ".." / path.parent.name / path.name).returncode == 3


def test_a_refused_process_does_not_repair_the_last_line(path, keeper):
    # The first process may be in the middle of this line. A line end here would cut it in two.
    with path.open("ab") as stream:
        stream.write(b'{"half')
    before = path.read_bytes()

    assert try_to_open(path).returncode == 3
    assert path.read_bytes() == before


def test_the_file_is_free_after_the_first_process_stops(path, keeper):
    keeper.stdin.close()
    assert keeper.wait(PATIENCE) == 0

    assert try_to_open(path).returncode == 0
    assert users(path) == ["keeper", "keeper"]
    assert verify_log(log_files(path)) == (2, None)


def test_two_files_in_one_folder_can_be_used_at_once(path, keeper):
    # So each process can be given a file of its own.
    for name in ("queries-2.jsonl", "queries.txt", "queries"):
        assert try_to_open(path.with_name(name)).returncode == 0


def test_the_same_process_cannot_open_the_file_twice(path):
    first = QueryLogger(path)
    try:
        # A RuntimeError, because the service already answers that with "unavailable".
        with pytest.raises(RuntimeError) as caught:
            QueryLogger(path).close()
        assert isinstance(caught.value, part("AuditLogInUse"))
        assert SETTING in str(caught.value)
        # Being refused must not free the file for a third one.
        assert try_to_open(path).returncode == 3
        write(first)
    finally:
        first.close()
    assert users(path) == ["alice"]


def test_a_log_that_could_not_be_opened_is_not_left_locked(path):
    # The lock is taken first, so a failure after it must give it up again.
    path.mkdir()
    with pytest.raises(OSError) as caught:
        QueryLogger(path)
    path.rmdir()

    # The error is still held here, and with it everything the failed attempt had open.
    assert caught.value is not None
    QueryLogger(path).close()


# --- a crash ---


@pytest.mark.parametrize("cut_short", [False, True])
def test_after_a_crash_the_file_works_again(path, keeper, cut_short):
    assert try_to_open(path).returncode == 3
    # Ends at once on both systems, without running any of its own code.
    keeper.kill()
    keeper.wait(PATIENCE)
    if cut_short:
        with path.open("ab") as stream:
            stream.write(b'{"half')

    # Windows may free the file a moment after the process is gone.
    wait_until(lambda: try_to_open(path).returncode == 0)

    lines = path.read_bytes().splitlines()
    assert json.loads(lines[-1])["user"] == "keeper"
    if cut_short:
        assert json.loads(lines[1])["event"] == "log_repaired"
    assert verify_log(log_files(path)) == (len(lines), None)
    assert len(lines) == (3 if cut_short else 2)


# --- the daily file ---


def test_the_daily_file_changes_while_the_log_is_locked(path):
    first = QueryLogger(path)
    write(first, "yesterday")
    first.close()
    # The day of the last change decides when the file is due.
    past = time.time() - 24 * 3600
    os.utime(path, (past, past))

    logger = QueryLogger(path)
    try:
        assert try_to_open(path).returncode == 3
        write(logger, "today")
        wait_until(lambda: len(log_files(path)) == 2 and users(path) == ["yesterday", "today"])
        # The new file is as closed to others as the old one.
        assert try_to_open(path).returncode == 3
        write(logger, "later")
    finally:
        logger.close()

    day = time.strftime("%Y-%m-%d", time.gmtime(past))
    # Nothing else may count as a log file, or verify-log would read it as one.
    assert [file.name for file in log_files(path)] == [f"queries.jsonl.{day}", "queries.jsonl"]
    assert users(path) == ["yesterday", "today", "later"]
    assert verify_log(log_files(path)) == (3, None)


# --- reading while the service runs ---


def test_verify_log_reads_the_file_while_another_process_writes_it(path, keeper):
    done = subprocess.run(
        [sys.executable, "-m", "src.cli", "verify-log", str(path)], cwd=ROOT,
        env=child_settings(), capture_output=True, text=True, encoding="utf-8", timeout=PATIENCE,
    )

    assert done.returncode == 0
    assert done.stdout.startswith("1 records in 1 files: the chain between them is unbroken")
    # Reading must not have ended the lock.
    assert try_to_open(path).returncode == 3


# --- closing ---


def test_the_file_stays_locked_until_the_writer_has_stopped(path):
    # close() gives up after a while. The writer can still write then, so nobody else may.
    logger = QueryLogger(path)
    writing, go_on = threading.Event(), threading.Event()
    write_one = logger._emit

    def slow(event):
        writing.set()
        go_on.wait(PATIENCE)
        return write_one(event)

    logger._emit = slow
    write(logger)
    assert writing.wait(PATIENCE)
    logger.close(timeout=0.05)
    try:
        assert try_to_open(path).returncode == 3
    finally:
        go_on.set()

    wait_until(lambda: try_to_open(path).returncode == 0)
    assert users(path) == ["alice", "keeper"]
    assert verify_log(log_files(path)) == (2, None)


# --- the service ---


def service(chunks=(Chunk("general/a.md#000", "general/a.md", "general", "holiday form"),)):
    return create_app(
        chunks=list(chunks), client_factory=object,
        auth=TokenAuth(WORKING["API_TOKEN_SECRET"], {"alice": (hashed("test-password"), "new_hire")}),
    )


def sign_in(client):
    return client.post("/auth/login", json={"username": "alice", "password": "test-password"}).status_code


def refusal(app):
    """Start an app that must refuse, and return the error."""
    with pytest.raises(RuntimeError) as caught:
        with TestClient(app):
            pass
    # The server prints an attached error too, and that one can quote the path.
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    return str(caught.value)


def test_a_new_app_can_use_the_file_after_the_old_one_has_closed(path):
    for _ in range(3):
        with TestClient(service()) as client:
            assert sign_in(client) == 200

    assert users(path) == ["alice"] * 3
    assert verify_log(log_files(path)) == (3, None)


def test_a_second_app_stops_at_startup_and_the_first_goes_on(path):
    with TestClient(service()) as client:
        problem = refusal(service())
        assert SETTING in problem and "zebra-folder" not in problem
        assert sign_in(client) == 200


def test_an_app_that_did_not_start_leaves_the_file_free(path):
    refusal(service(chunks=()))

    assert try_to_open(path).returncode == 0


def test_a_log_that_cannot_be_opened_stops_startup(path, monkeypatch):
    # The log is now opened at startup, so this is found there too. A folder is not a file.
    monkeypatch.setenv(SETTING, str(path.parent))

    problem = refusal(service())

    assert SETTING in problem and "zebra-folder" not in problem


def test_the_real_server_stops_when_another_process_has_the_log(path, keeper, tmp_path):
    database = tmp_path / "chunks.db"
    put(database)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    settings = {
        name: value for name, value in child_settings().items()
        if not name.startswith(("OIDC_", "API_", "LIMIT_"))
    }
    command = [sys.executable, "-m", "uvicorn", "src.api.app:app", "--port", str(port)]

    try:
        done = subprocess.run(
            command, cwd=ROOT, env={**settings, **WORKING, "CHUNK_DB_PATH": str(database)},
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=PATIENCE,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the server started with a log that another process is using")

    assert done.returncode != 0
    assert SETTING in done.stderr
    assert "zebra-folder" not in done.stderr
    assert "Uvicorn running" not in done.stderr
