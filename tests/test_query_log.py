"""Behavioral tests for private, asynchronous query logs."""

import json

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
