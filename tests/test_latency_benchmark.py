import json

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk

from eval.benchmark_latency import BENCHMARK_CASES, BenchmarkCase, percentile, run_benchmark


SECRET = "benchmark-test-secret-that-is-long-enough"


def test_default_cases_cover_every_role_and_both_outcomes():
    cases_by_role = {}
    for case in BENCHMARK_CASES:
        cases_by_role.setdefault(case.role, set()).add(case.answerable)

    assert set(cases_by_role) == {"new_hire", "hr", "finance", "engineer"}
    assert all(outcomes == {False, True} for outcomes in cases_by_role.values())


def test_percentile_uses_nearest_rank_and_handles_no_measurements():
    assert percentile([10.0, 20.0, 30.0, 40.0], 50) == 20.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 95) == 40.0
    assert percentile([], 95) is None


def test_benchmark_reports_all_ask_requests_and_logged_usage(tmp_path):
    users = {"alice": ("test-password", "finance")}
    auth = TokenAuth(secret=SECRET, users=users)
    chunks = [
        Chunk(
            "finance/expenses.md#000",
            "finance/expenses.md",
            "finance",
            "submit an expense reimbursement with receipts",
        )
    ]
    calls = []

    class FakeProvider:
        def generate(self, _prompt):
            calls.append("called")
            return Completion(
                json.dumps(
                    {
                        "answer": "Submit the expense with receipts.",
                        "citations": ["finance/expenses.md#000"],
                    }
                ),
                prompt_tokens=17,
                completion_tokens=5,
            )

    app = create_app(
        chunks=chunks,
        client_factory=FakeProvider,
        auth=auth,
    )
    cases = (
        BenchmarkCase(
            "finance-answerable",
            "finance",
            "How do I submit an expense reimbursement?",
            True,
        ),
        BenchmarkCase(
            "finance-unanswerable",
            "finance",
            "What is the quasarflux teleport visa policy?",
            False,
        ),
    )

    report = run_benchmark(
        app,
        users,
        cases,
        query_log_path=tmp_path / "queries.jsonl",
        provider_call_count=lambda: len(calls),
    )

    assert report["sample_count"] == 2
    assert report["request_count"] == 2
    assert report["failure_count"] == 0
    assert report["failures"] == []
    assert report["p50_ms"] is not None
    assert report["p95_ms"] is not None
    assert report["llm_invocations"] == 1
    assert report["provider_http_attempt_upper_bound"] >= 1
    assert report["prompt_tokens"] == 17
    assert report["completion_tokens"] == 5
    assert [sample["sample_id"] for sample in report["samples"]] == [
        "finance-answerable",
        "finance-unanswerable",
    ]
    assert all(sample["latency_ms"] is not None for sample in report["samples"])


def test_benchmark_counts_failed_requests_in_latency_and_failures(tmp_path):
    users = {"alice": ("test-password", "finance")}
    auth = TokenAuth(secret=SECRET, users=users)
    chunks = [
        Chunk(
            "finance/expenses.md#000",
            "finance/expenses.md",
            "finance",
            "submit an expense reimbursement with receipts",
        )
    ]
    calls = []

    class FailingProvider:
        def generate(self, _prompt):
            calls.append("called")
            raise RuntimeError("provider unavailable")

    app = create_app(chunks=chunks, client_factory=FailingProvider, auth=auth)
    cases = (
        BenchmarkCase(
            "finance-provider-failure",
            "finance",
            "How do I submit an expense reimbursement?",
            True,
        ),
    )

    report = run_benchmark(
        app,
        users,
        cases,
        query_log_path=tmp_path / "queries.jsonl",
        provider_call_count=lambda: len(calls),
    )

    assert report["sample_count"] == 1
    assert report["request_count"] == 1
    assert report["failure_count"] == 1
    assert report["failures"][0]["sample_id"] == "finance-provider-failure"
    assert report["samples"][0]["latency_ms"] is not None
    assert report["p95_ms"] is not None
    assert report["samples"][0]["status_code"] == 503
    assert report["llm_invocations"] == 1


def test_missing_role_credentials_remain_visible_as_sample_failures(tmp_path):
    users = {"alice": ("test-password", "finance")}
    auth = TokenAuth(secret=SECRET, users=users)
    app = create_app(
        chunks=[
            Chunk(
                "finance/expenses.md#000",
                "finance/expenses.md",
                "finance",
                "expense reimbursement",
            )
        ],
        auth=auth,
    )
    cases = (
        BenchmarkCase(
            "hr-answerable",
            "hr",
            "What is the parental leave policy?",
            True,
        ),
    )

    report = run_benchmark(
        app,
        users,
        cases,
        query_log_path=tmp_path / "queries.jsonl",
        provider_call_count=lambda: 0,
    )

    assert report["sample_count"] == 1
    assert report["request_count"] == 0
    assert report["measured_request_count"] == 0
    assert report["p50_ms"] is None
    assert report["p95_ms"] is None
    assert report["failure_count"] == 1
    assert report["failures"] == [
        {"sample_id": "hr-answerable", "reason": "no configured account for role"}
    ]
