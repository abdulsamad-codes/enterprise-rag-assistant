"""A disk or a computer that fails in the middle of a line must not look like tampering (FR-18).

Before, the log kept the half line and the next try was written behind it, or a line that was
already written came a second time. verify-log then reported a change that nobody had made, for as
long as the file was kept. An alarm that is false this often is soon ignored.
"""

import hashlib
import json
import os
import time

import pytest

from src import cli
from src.core import query_log
from src.core.query_log import QueryLogger, log_files, verify_log

PRIVATE = "how much does the director earn"


class Disk:
    """Lets each write put only its first part into the file, and then fail."""

    def __init__(self):
        self.works = True
        self.part = None  # How much of a line still arrives: a function of the line.
        self.can_cut = True
        self.silent = False  # Take a part and report no error, as a system may do.
        self.failures = 0

    def wrap(self, stream):
        disk = self

        class Stream:
            def write(self, text):
                if disk.works:
                    return stream.write(text)
                size = disk.part(text)
                stream.write(text[:size])
                stream.flush()
                disk.failures += 1
                if disk.silent:
                    disk.works = True
                    return size
                raise OSError(28, "No space left on device")

            def truncate(self, *size):
                disk.check_cut()
                return stream.truncate(*size)

            def __getattr__(self, name):
                return getattr(stream, name)

        return Stream()

    def check_cut(self):
        if not self.can_cut:
            raise OSError(5, "Input/output error")


@pytest.fixture
def disk(monkeypatch):
    disk = Disk()
    real_open = query_log._QueryFileHandler._open
    monkeypatch.setattr(
        query_log._QueryFileHandler, "_open", lambda handler: disk.wrap(real_open(handler))
    )
    # The other two ways to shorten a file.
    for name in ("truncate", "ftruncate"):
        real = getattr(os, name)

        def cut(file, size, real=real):
            disk.check_cut()
            return real(file, size)

        monkeypatch.setattr(os, name, cut)
    return disk


@pytest.fixture
def path(tmp_path):
    return tmp_path / "queries.jsonl"


@pytest.fixture
def logger(path, disk):
    logger = QueryLogger(path, content_logging=True, retry_delay=0.01)
    yield logger
    logger.close(timeout=1)


def wait_until(ready):
    end = time.monotonic() + 10
    while not ready():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.01)


def write(logger, user):
    logger.record_sign_in(user=user, status="success", request_id="1")


def rows(path):
    """Every line of every file. Fails if one of them is not a whole record."""
    return [json.loads(line) for file in log_files(path) for line in file.read_bytes().splitlines()]


def users(path):
    return [row.get("user") for row in rows(path)]


def assert_whole(path, *expected):
    assert users(path) == list(expected)
    assert path.read_bytes().endswith(b"\n")
    assert verify_log(log_files(path)) == (len(expected), None)


# --- the disk fails while the service runs ---


PARTS = {
    "nothing": lambda text: 0,
    "one letter": lambda text: 1,
    "half": lambda text: len(text) // 2,
    "all but the end of the line": lambda text: len(text) - 1,
    # The disk reports a failure although everything arrived.
    "everything": len,
}


@pytest.mark.parametrize("part", PARTS.values(), ids=PARTS)
def test_a_record_is_written_once_and_whole_after_the_disk_recovers(logger, path, disk, part):
    write(logger, "before")
    wait_until(lambda: path.read_bytes().endswith(b"\n"))
    disk.part, disk.works = part, False
    write(logger, "during")
    wait_until(lambda: disk.failures >= 3)  # Several tries, so several pieces.

    disk.works = True
    wait_until(logger.is_working)
    write(logger, "after")
    logger.close()

    assert_whole(path, "before", "during", "after")


def test_a_write_that_takes_only_a_part_is_completed(logger, path, disk):
    disk.part, disk.silent, disk.works = PARTS["half"], True, False
    write(logger, "first")
    write(logger, "second")
    logger.close()

    assert disk.failures == 1
    assert_whole(path, "first", "second")


def test_the_very_first_record_can_fail_too(logger, path, disk):
    disk.part, disk.works = PARTS["half"], False
    write(logger, "first")
    wait_until(lambda: disk.failures >= 2)

    disk.works = True
    wait_until(logger.is_working)
    logger.close()

    assert_whole(path, "first")


def test_a_piece_that_cannot_be_removed_yet_is_removed_before_the_next_try(logger, path, disk):
    write(logger, "before")
    wait_until(lambda: path.read_bytes().endswith(b"\n"))
    # A piece that is too short to hold the name.
    disk.part, disk.can_cut, disk.works = lambda text: 30, False, False
    write(logger, "during")
    wait_until(lambda: disk.failures >= 1)

    # Writing works again, but the piece is still there and cannot be removed.
    disk.works = True
    time.sleep(0.2)
    # Behind the piece, a record would be lost in one long broken line.
    assert path.read_bytes().count(b'"during"') == 0
    assert not logger.is_working()

    disk.can_cut = True
    wait_until(logger.is_working)
    logger.close()
    assert_whole(path, "before", "during")


def test_closing_while_the_disk_fails_leaves_no_piece(logger, path, disk):
    write(logger, "before")
    wait_until(lambda: path.read_bytes().endswith(b"\n"))
    disk.part, disk.works = PARTS["half"], False
    write(logger, "during")
    wait_until(lambda: disk.failures >= 1)

    logger.close()

    # The last record is lost with the disk. The log itself stays good.
    assert_whole(path, "before")


def test_the_first_record_of_a_new_day_can_fail(path, disk):
    first = QueryLogger(path)
    write(first, "yesterday")
    first.close()
    past = time.time() - 24 * 3600
    os.utime(path, (past, past))
    logger = QueryLogger(path, retry_delay=0.01)
    disk.part, disk.works = PARTS["half"], False
    write(logger, "today")
    wait_until(lambda: disk.failures >= 2)

    disk.works = True
    wait_until(logger.is_working)
    logger.close()

    assert len(log_files(path)) == 2
    assert_whole(path, "yesterday", "today")


def test_a_piece_does_not_move_into_the_file_of_yesterday(logger, path, disk):
    write(logger, "before")
    wait_until(lambda: path.read_bytes().endswith(b"\n"))
    disk.part, disk.can_cut, disk.works = PARTS["half"], False, False
    write(logger, "during")
    wait_until(lambda: disk.failures >= 1)

    logger._handler.rolloverAt = int(time.time()) - 1  # Midnight passes while the piece is there.
    disk.can_cut = disk.works = True
    wait_until(logger.is_working)
    logger.close()

    assert len(log_files(path)) == 2
    assert_whole(path, "before", "during")


def test_the_new_file_of_a_day_can_fail_to_open(path, disk, monkeypatch):
    first = QueryLogger(path)
    write(first, "yesterday")
    first.close()
    past = time.time() - 24 * 3600
    os.utime(path, (past, past))
    logger = QueryLogger(path, retry_delay=0.01)
    real_open, tries = query_log._QueryFileHandler._open, []

    def fails_once(handler):
        tries.append(1)
        if len(tries) == 1:
            raise OSError(24, "Too many open files")
        return real_open(handler)

    monkeypatch.setattr(query_log._QueryFileHandler, "_open", fails_once)
    write(logger, "today")
    # Not by reading the file: Windows refuses that while it is being renamed.
    wait_until(lambda: len(tries) >= 2 and logger.is_working())
    logger.close()

    assert_whole(path, "yesterday", "today")


# --- somebody changes the file while the service runs ---


def test_a_line_that_somebody_adds_is_never_removed(logger, path, disk):
    write(logger, "before")
    wait_until(lambda: path.read_bytes().endswith(b"\n"))
    with path.open("ab") as stream:
        stream.write(b'{"user": "stranger"}\n')
    disk.part, disk.works = PARTS["half"], False
    write(logger, "during")
    wait_until(lambda: disk.failures >= 2)
    disk.works = True
    wait_until(logger.is_working)
    logger.close()

    assert users(path) == ["before", "stranger", "during"]
    assert verify_log(log_files(path))[1] is not None


def test_a_file_that_somebody_empties_is_not_filled_with_zeros(logger, path, disk):
    write(logger, "before")
    wait_until(lambda: path.read_bytes().endswith(b"\n"))
    disk.part, disk.can_cut, disk.works = lambda text: 30, False, False
    write(logger, "during")
    wait_until(lambda: disk.failures >= 1)
    with path.open("r+b") as stream:
        stream.truncate(0)
    disk.can_cut = disk.works = True
    wait_until(logger.is_working)
    logger.close()

    assert users(path) == ["during"]


# --- the computer or the program stops in the middle of a line ---


def record(previous, **fields):
    return json.dumps({"timestamp": "2026-12-25T08:00:00+00:00", **fields, "previous": previous}).encode()


FIRST = record(None, user="before")
SECOND = record(hashlib.sha256(FIRST).hexdigest(), user="cut", question=PRIVATE)


def start_and_write(path, user="after"):
    logger = QueryLogger(path)
    write(logger, user)
    logger.close()


@pytest.mark.parametrize("size", [1, 40, len(SECOND) // 2, len(SECOND) - 1])
def test_a_half_line_from_a_crash_is_removed_and_noted(path, size):
    path.write_bytes(FIRST + b"\n" + SECOND[:size])

    start_and_write(path)

    before, repair, after = rows(path)
    assert (before["user"], after["user"]) == ("before", "after")
    # Removed, but not in silence: whoever reads the log must see that something was cut off.
    assert (repair["event"], repair["removed_bytes"]) == ("log_repaired", size)
    assert repair["timestamp"]
    assert verify_log(log_files(path)) == (3, None)


def test_the_note_does_not_repeat_what_was_removed(path):
    piece = SECOND[: SECOND.index(b"earn") + 4]
    path.write_bytes(FIRST + b"\n" + piece)

    start_and_write(path)

    # The piece can hold a question, which is stored only when somebody has switched that on.
    assert b"director" not in path.read_bytes()


def test_a_file_that_holds_only_a_half_line_starts_again(path):
    path.write_bytes(FIRST[:30])

    start_and_write(path)

    repair, after = rows(path)
    assert (repair["event"], repair["previous"]) == ("log_repaired", None)
    assert verify_log(log_files(path)) == (2, None)


@pytest.mark.parametrize("end", [b"", b"\r"], ids=["no line end", "half a Windows line end"])
def test_a_whole_record_without_its_line_end_is_kept(path, end):
    # Only the line end is missing. Removing the line would lose a record that is really there.
    path.write_bytes(FIRST + b"\n" + SECOND + end)

    start_and_write(path)

    assert users(path) == ["before", "cut", "after"]
    assert verify_log(log_files(path)) == (3, None)


def test_a_half_line_from_yesterday_is_repaired_before_the_new_file_starts(path):
    path.write_bytes(FIRST + b"\n" + SECOND[:40])
    past = time.time() - 24 * 3600
    os.utime(path, (past, past))

    start_and_write(path)

    assert len(log_files(path)) == 2
    assert [row.get("event") for row in rows(path)] == [None, "log_repaired", "sign_in"]
    assert verify_log(log_files(path)) == (3, None)


def test_a_good_log_gets_no_note(path):
    start_and_write(path, "one")
    start_and_write(path, "two")

    assert_whole(path, "one", "two")


def test_a_last_line_longer_than_any_record_is_kept_and_reported(path, monkeypatch):
    monkeypatch.setattr(query_log, "_TAIL_BYTES", 1000)
    data = FIRST + b"\n" + b"x" * 5000
    path.write_bytes(data)

    start_and_write(path)

    assert path.read_bytes().startswith(data + b"\n")
    assert verify_log(log_files(path))[1] is not None


# --- a real change is still reported ---


CHANGES = {
    # It ends like a line, so no crash made it.
    "a broken line at the end": lambda data: data + b'{"half\n',
    "a broken line in the middle": lambda data: data.replace(FIRST, FIRST[:30]),
    "another name": lambda data: data.replace(b'"before"', b'"nobody"'),
    "a missing line": lambda data: data.replace(FIRST + b"\n" + SECOND + b"\n", FIRST + b"\n"),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
def test_a_restart_does_not_repair_a_change(path, change):
    third = record(hashlib.sha256(SECOND).hexdigest(), user="third")
    data = change(FIRST + b"\n" + SECOND + b"\n" + third + b"\n")
    path.write_bytes(data)

    start_and_write(path)

    # Only a missing line end shows that a crash is to blame. Everything else stays as it is.
    assert path.read_bytes().startswith(data)
    assert verify_log(log_files(path))[1] is not None


def test_verify_log_tells_how_often_the_log_was_repaired(path, capsys):
    path.write_bytes(FIRST + b"\n" + SECOND[:40])
    start_and_write(path)

    assert cli.main(["verify-log", str(path)]) == 0

    # Somebody could also cut the end off on purpose, so a person has to compare the times.
    assert "repaired 1 time" in capsys.readouterr().out


def test_verify_log_does_not_mention_repairs_when_there_were_none(path, capsys):
    start_and_write(path)

    assert cli.main(["verify-log", str(path)]) == 0
    assert "repaired" not in capsys.readouterr().out
