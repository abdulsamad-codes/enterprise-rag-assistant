"""The audit log starts a new file each day, and a problem with that must not stop the service.

On Windows a file cannot be renamed while another program, such as a backup, has it open. Before,
the service then refused every sign-in and question from midnight until that program let go.
A record that cannot be written still stops the service. Only the change of the file may wait.
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from src.core import query_log
from src.core.query_log import QueryLogger, log_files, verify_log

DAY = 24 * 3600
KEPT = 7  # Older files that are kept next to the current one.


def wait_until(ready):
    end = time.monotonic() + 10
    while not ready():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.01)


class Clock:
    def __init__(self):
        # Noon, so that adding a day always passes exactly one midnight.
        self.start = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
        self.passed = 0

    def time(self):
        return self.start.timestamp() + self.passed

    def day(self, number=0):
        return (self.start + timedelta(days=number)).strftime("%Y-%m-%d")


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(time, "time", clock.time)
    return clock


@pytest.fixture
def path(tmp_path):
    return tmp_path / "queries.jsonl"


@pytest.fixture
def logger(path, clock):
    logger = QueryLogger(path, retry_delay=0.01)
    yield logger
    logger.close(timeout=1)


class Renames:
    """Refuses to rename the log, as Windows does while another program has it open."""

    def __init__(self):
        self.blocked = False
        self.refused = 0


@pytest.fixture
def renames(monkeypatch):
    state = Renames()
    for name in ("rename", "replace"):
        real = getattr(os, name)

        def move(source, target, *rest, real=real, **more):
            if state.blocked:
                state.refused += 1
                raise PermissionError(13, "The file is being used by another process")
            return real(source, target, *rest, **more)

        monkeypatch.setattr(os, name, move)
    return state


def users(file):
    return [json.loads(line)["user"] for line in file.read_bytes().splitlines()]


def everyone(path):
    return [user for file in log_files(path) for user in users(file)]


def write(logger, path, *names):
    """Record these names one by one, and wait until each one is in a file."""
    for name in names:
        last = logger._previous
        # Raises when the service would refuse the request.
        logger.record_sign_in(user=name, status="success", request_id="1")
        wait_for(logger, path, name, last)


def wait_for(logger, path, name, last):
    """Wait until the writer is past the line `last`, and only then look for the name.

    Reading the files to see whether it is ready would hold them open. On Windows that alone
    stops the daily change, and the test would then cause the problem it looks for.
    """
    wait_until(lambda: logger._previous != last and logger.is_working())
    assert name in everyone(path)


def dated(path, day):
    return path.with_name(f"{path.name}.{day}")


def assert_unbroken(path, *names):
    assert everyone(path) == list(names)
    assert verify_log(log_files(path)) == (len(names), None)


# --- the normal change ---


def test_a_new_file_starts_each_day(logger, path, clock):
    write(logger, path, "monday")
    clock.passed = DAY
    write(logger, path, "tuesday")
    clock.passed = 2 * DAY
    write(logger, path, "wednesday")

    assert users(dated(path, clock.day(0))) == ["monday"]
    assert users(dated(path, clock.day(1))) == ["tuesday"]
    assert users(path) == ["wednesday"]
    assert_unbroken(path, "monday", "tuesday", "wednesday")


# --- another program has the log open at midnight ---


def test_the_service_goes_on_in_the_same_file(logger, path, clock, renames):
    write(logger, path, "before")
    renames.blocked, clock.passed = True, DAY

    write(logger, path, "one", "two", "three")

    assert renames.refused >= 1
    assert log_files(path) == [path]
    assert_unbroken(path, "before", "one", "two", "three")


def test_the_service_goes_on_while_a_real_program_reads_the_log(logger, path, clock):
    write(logger, path, "before")
    with path.open("rb"):  # Windows then refuses to rename the file. Linux does not mind.
        clock.passed = DAY
        write(logger, path, "one", "two")

    assert_unbroken(path, "before", "one", "two")


def test_the_file_changes_soon_after_the_other_program_lets_go(logger, path, clock, renames):
    write(logger, path, "before")
    renames.blocked, clock.passed = True, DAY
    write(logger, path, "waiting")

    renames.blocked = False
    clock.passed += 5 * 60
    write(logger, path, "after")

    # Without a restart, and named after the day on which the file was started.
    assert users(dated(path, clock.day(0))) == ["before", "waiting"]
    assert users(path) == ["after"]
    assert_unbroken(path, "before", "waiting", "after")


def test_the_change_is_not_tried_for_every_record(logger, path, clock, renames):
    write(logger, path, "before")
    renames.blocked, clock.passed = True, DAY

    # Each try closes the file and opens it again, and the program may hold it for hours.
    write(logger, path, *(f"user{number}" for number in range(30)))

    assert 1 <= renames.refused <= 3


def test_a_file_that_is_held_for_days_loses_nothing(logger, path, clock, renames):
    write(logger, path, "monday")
    renames.blocked = True
    for number, name in enumerate(("tuesday", "wednesday", "thursday"), start=1):
        clock.passed = number * DAY
        write(logger, path, name)
    renames.blocked = False
    clock.passed += 5 * 60
    write(logger, path, "later")
    clock.passed = 4 * DAY
    write(logger, path, "friday")

    # One file for the days it was held, and then one file a day again.
    assert users(dated(path, clock.day(0))) == ["monday", "tuesday", "wednesday", "thursday"]
    assert users(dated(path, clock.day(3))) == ["later"]
    assert users(path) == ["friday"]
    assert_unbroken(path, "monday", "tuesday", "wednesday", "thursday", "later", "friday")


def test_a_start_while_the_file_is_held(path, clock, renames):
    first = QueryLogger(path)
    write(first, path, "yesterday")
    first.close()
    clock.passed = DAY
    renames.blocked = True

    second = QueryLogger(path, retry_delay=0.01)
    write(second, path, "today", "again")
    second.close()

    assert_unbroken(path, "yesterday", "today", "again")


# --- other things that can go wrong at midnight ---


def test_an_old_file_that_cannot_be_deleted_does_not_stop_the_service(
    logger, path, clock, monkeypatch
):
    held = dated(path, clock.day(0))
    blocked = [True]
    for name in ("remove", "unlink"):
        real = getattr(os, name)

        def delete(file, *rest, real=real, **more):
            if blocked[0] and os.fspath(file) == str(held):
                raise PermissionError(13, "The file is being used by another process")
            return real(file, *rest, **more)

        monkeypatch.setattr(os, name, delete)
    names = [f"day{number}" for number in range(KEPT + 4)]
    for number, name in enumerate(names[:-1]):
        clock.passed = number * DAY
        write(logger, path, name)
    # The one that is held stays, and the days after it still have a file each.
    assert users(held) == ["day0"]
    assert users(path) == [names[-2]]

    blocked[0] = False
    clock.passed = (len(names) - 1) * DAY
    write(logger, path, names[-1])

    # Deleted with the next change: private records may not stay for ever.
    assert everyone(path) == names[-(KEPT + 1):]


def test_an_old_file_that_cannot_be_deleted_delays_no_record(path, clock, monkeypatch):
    for number in range(1, KEPT + 2):
        dated(path, clock.day(-number)).write_bytes(b'{"user": "old"}\n')

    def refuse(*_file, **_more):
        raise PermissionError(13, "The file is being used by another process")

    monkeypatch.setattr(os, "remove", refuse)
    monkeypatch.setattr(os, "unlink", refuse)
    # A failed write would be tried again only after a minute, and refuse everybody until then.
    logger = QueryLogger(path, retry_delay=60)
    write(logger, path, "monday")
    clock.passed = DAY
    write(logger, path, "tuesday", "again")
    logger.close()

    assert users(path) == ["tuesday", "again"]


def test_the_file_still_changes_after_a_day_when_the_new_file_did_not_open(
    logger, path, clock, monkeypatch
):
    write(logger, path, "monday")
    real_open, failures = query_log._QueryFileHandler._open, []

    def fails_once(handler):
        if not failures:
            failures.append(1)
            raise OSError(24, "Too many open files")
        return real_open(handler)

    monkeypatch.setattr(query_log._QueryFileHandler, "_open", fails_once)
    clock.passed = DAY
    write(logger, path, "tuesday")
    clock.passed = 2 * DAY
    write(logger, path, "wednesday")

    assert failures
    assert users(dated(path, clock.day(1))) == ["tuesday"]
    assert_unbroken(path, "monday", "tuesday", "wednesday")


def test_a_file_with_that_name_is_never_overwritten(logger, path, clock):
    write(logger, path, "monday")
    taken = dated(path, clock.day(0))
    other = b'{"user": "somebody"}\n'
    taken.write_bytes(other)
    clock.passed = DAY
    write(logger, path, "tuesday")
    clock.passed = 2 * DAY
    write(logger, path, "wednesday")

    assert taken.read_bytes() == other
    # Both days share a file, and the next day has its own again.
    assert users(dated(path, clock.day(1))) == ["monday", "tuesday"]
    assert users(path) == ["wednesday"]


# --- a record that cannot be written still stops the service ---


def test_a_failed_write_after_a_blocked_change_is_still_refused(
    logger, path, clock, renames, monkeypatch
):
    write(logger, path, "before")
    renames.blocked, clock.passed = True, DAY
    write(logger, path, "one")

    def full(_handler, _record):
        raise OSError(28, "No space left on device")

    last = logger._previous
    with monkeypatch.context() as broken:
        broken.setattr(query_log._QueryFileHandler, "emit", full)
        logger.record_sign_in(user="two", status="success", request_id="1")
        wait_until(lambda: not logger.is_working())
        with pytest.raises(RuntimeError):
            logger.record_sign_in(user="three", status="success", request_id="1")
    wait_for(logger, path, "two", last)

    assert_unbroken(path, "before", "one", "two")
