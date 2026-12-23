"""Behavioral tests for private, asynchronous query logs."""

import json
import time
from threading import Event, Thread

import pytest

from src.core.query_log import QueryLogger


def read_events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_content_is_omitted_by_default_and_role_is_sanitized(tmp_path):
    path = tmp_path / "queries.jsonl"
    logger = QueryLogger(path)
    logger.record(
        role="finance\n" + "x" * 100,
        retrieved=[("finance/a.md#000", 1.25)],
        citations=["finance/a.md#000"],
        latency_ms=12.5,
        prompt_tokens=10,
        completion_tokens=4,
        status="found",
        question="private question",
        answer="private answer",
    )
    logger.close()

    event, = read_events(path)
    assert len(event["role"]) <= 64
    assert "\n" not in event["role"]
    assert event["retrieved"] == [{"chunk_id": "finance/a.md#000", "score": 1.25}]
    assert event["citations"] == ["finance/a.md#000"]
    assert event["latency_ms"] == 12.5
    assert event["prompt_tokens"] == 10
    assert event["completion_tokens"] == 4
    assert "question" not in event and "answer" not in event


def test_content_is_recorded_only_when_enabled(tmp_path):
    path = tmp_path / "queries.jsonl"
    logger = QueryLogger(path, content_logging=True)
    logger.record(
        role="hr", retrieved=[], citations=[], latency_ms=1,
        status="not_found", question="leave?", answer="not found",
    )
    logger.close()

    event, = read_events(path)
    assert event["question"] == "leave?"
    assert event["answer"] == "not found"
    assert event["prompt_tokens"] is None


def test_close_drains_all_queued_events(tmp_path):
    path = tmp_path / "queries.jsonl"
    logger = QueryLogger(path)
    for _ in range(20):
        logger.record(role="hr", retrieved=[], citations=[], latency_ms=1, status="not_found")
    logger.close()

    assert len(read_events(path)) == 20


class _ControllableHandler:
    """Stands in for the file handler so a write failure can be turned on and off.

    The seam is the handler because that is where the real failure lives: a full disk, a
    revoked permission, a rotated-away directory. Everything above it is unchanged.
    """

    def __init__(self):
        self.failing = False
        self.written = []
        self.closed = False

    def handle(self, record):
        if self.failing:
            raise OSError("disk full")
        self.written.append(record.getMessage())

    def setFormatter(self, _formatter):
        pass

    def close(self):
        self.closed = True


def _event(**overrides):
    event = dict(role="hr", retrieved=[], citations=[], latency_ms=1.0, status="found")
    event.update(overrides)
    return event


def _wait_until(predicate, timeout=2.0):
    """Poll instead of sleeping a fixed time, so the test is neither flaky nor slow."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_a_failed_write_is_retried_rather_than_dropped(tmp_path):
    # Today the event is dequeued, the write raises, and the event is gone: the one record
    # of a query that was refused because it could not be logged is itself not logged.
    logger = QueryLogger(tmp_path / "queries.jsonl", retry_delay=0.01)
    handler = _ControllableHandler()
    logger._handler = handler
    handler.failing = True

    logger.record(**_event())
    assert _wait_until(lambda: logger._failed), "the failure should be visible to callers"

    handler.failing = False

    assert _wait_until(lambda: handler.written), "the pending event should be written once it can be"
    logger.close()


def test_the_logger_accepts_events_again_once_a_write_succeeds(tmp_path):
    # The latch is unresettable by construction, not merely unreset: _failed blocks the
    # only path that enqueues an event, so no write can reach the handler, so no write can
    # ever succeed, so nothing could clear it even if a reset existed. One transient disk
    # error therefore ends the process's ability to answer anything at all.
    logger = QueryLogger(tmp_path / "queries.jsonl", retry_delay=0.01)
    handler = _ControllableHandler()
    logger._handler = handler
    handler.failing = True

    logger.record(**_event())
    assert _wait_until(lambda: logger._failed)
    with pytest.raises(RuntimeError):
        logger.record(**_event())

    handler.failing = False

    assert _wait_until(lambda: not logger._failed), "recovery must not depend on a restart"
    logger.record(**_event(role="finance"))
    assert _wait_until(lambda: any("finance" in line for line in handler.written))
    logger.close()


def test_the_logger_keeps_refusing_while_writes_keep_failing(tmp_path):
    # The fail-closed policy is deliberate: an answer that cannot be logged is not served,
    # because this system's logs are its record of who was shown which document. Recovery
    # must not weaken that, so this guards the policy rather than the bug.
    logger = QueryLogger(tmp_path / "queries.jsonl", retry_delay=0.01)
    handler = _ControllableHandler()
    logger._handler = handler
    handler.failing = True

    logger.record(**_event())
    assert _wait_until(lambda: logger._failed)

    for _ in range(3):
        with pytest.raises(RuntimeError):
            logger.record(**_event())
    assert handler.written == []
    logger.close()


def test_close_returns_while_a_write_is_still_failing(tmp_path):
    # Retrying must not make shutdown depend on a disk that may never come back.
    logger = QueryLogger(tmp_path / "queries.jsonl", retry_delay=0.01)
    handler = _ControllableHandler()
    logger._handler = handler
    handler.failing = True

    logger.record(**_event())
    assert _wait_until(lambda: logger._failed)

    # close() is called on its own thread and bounded, because the regression this guards
    # against is close() never returning. A test that catches that by hanging would hand
    # the failure to CI's job timeout minutes later instead of reporting it here.
    done = Event()
    Thread(target=lambda: (logger.close(timeout=0.5), done.set()), daemon=True).start()

    # Two separate guarantees, and both matter. close() must come back at all, and the
    # writer must actually have stopped rather than been abandoned mid-retry.
    assert done.wait(timeout=5.0), "close() must return while a write is still failing"
    assert not logger._worker.is_alive(), "the writer should have seen the shutdown sentinel"


def test_close_does_not_wait_for_a_writer_that_never_stops(tmp_path):
    """The shutdown guard, tested directly rather than left as untested defence.

    A writer wedged on a disk that never answers is the case the bound exists for, and it
    cannot be produced through the public surface: correct code always sees the sentinel.
    So the writer is replaced by one that ignores it, which is what a wedged write looks
    like from close()'s point of view.
    """
    logger = QueryLogger(tmp_path / "queries.jsonl", retry_delay=0.01)
    handler = _ControllableHandler()
    logger._handler = handler

    logger.close()
    assert not logger._worker.is_alive()

    # Re-open and stand a thread that will not stop in the writer's place.
    logger._closed = False
    handler.closed = False
    stuck = Event()
    logger._worker = Thread(target=stuck.wait, daemon=True)
    logger._worker.start()

    # Off-thread and bounded: if close() ever waits without a limit, this reports it here
    # instead of leaving the run to be killed by CI's job timeout.
    done = Event()
    Thread(target=lambda: (logger.close(timeout=0.1), done.set()), daemon=True).start()

    try:
        assert done.wait(timeout=2.0), "close() must not wait on a writer that is not coming back"
        # The handler is left open on purpose: closing it under a live writer would race
        # that writer's next emit.
        assert handler.closed is False
    finally:
        stuck.set()
