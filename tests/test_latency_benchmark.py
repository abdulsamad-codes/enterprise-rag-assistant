import json

from fastapi.testclient import TestClient
from httpx import Response
import pytest

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed

from eval.benchmark_latency import _load_users, BENCHMARK_CASES, BenchmarkCase, percentile, run_benchmark


SECRET = "benchmark-test-secret-that-is-long-enough"


def test_default_cases_cover_every_role_and_both_outcomes():
    cases_by_role = {}
    for case in BENCHMARK_CASES:
        cases_by_role.setdefault(case.role, set()).add(case.answerable)

    assert set(cases_by_role) == {"new_hire", "hr", "finance", "engineer"}
    assert all(outcomes == {False, True} for outcomes in cases_by_role.values())


def test_benchmark_passwords_come_from_their_own_setting(monkeypatch):
    entry = {"password_hash": hashed("test-password"), "role": "finance"}
    monkeypatch.setenv("API_USERS_JSON", json.dumps({"alice": entry}))
    monkeypatch.setenv("BENCHMARK_PASSWORDS_JSON", json.dumps({"alice": "test-password"}))
    assert _load_users() == {"alice": ("test-password", "finance")}

    for bad in ("", "[]", "{}"):
        monkeypatch.setenv("BENCHMARK_PASSWORDS_JSON", bad)
        with pytest.raises(ValueError):
            _load_users()


def test_percentile_uses_nearest_rank_and_handles_no_measurements():
    assert percentile([10.0, 20.0, 30.0, 40.0], 50) == 20.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 95) == 40.0
    assert percentile([], 95) is None


def test_benchmark_reports_all_ask_requests_and_logged_usage(tmp_path):
    users = {"alice": ("test-password", "finance")}
    auth = TokenAuth(secret=SECRET, users={"alice": (hashed("test-password"), "finance")})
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
    auth = TokenAuth(secret=SECRET, users={"alice": (hashed("test-password"), "finance")})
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


@pytest.mark.parametrize(
    "malformed_body",
    [
        pytest.param(["private response contents"], id="array"),
        pytest.param(None, id="null"),
        pytest.param("private response contents", id="string"),
        pytest.param(17, id="number"),
        pytest.param({}, id="missing-found"),
        pytest.param({"found": None}, id="null-found"),
        pytest.param({"found": "private response contents"}, id="non-boolean-found"),
        pytest.param(b"private response contents", id="invalid-json"),
    ],
)
def test_malformed_ask_response_is_failed_and_later_samples_continue(
    tmp_path, monkeypatch, malformed_body
):
    users = {"alice": ("test-password", "finance")}
    auth = TokenAuth(secret=SECRET, users={"alice": (hashed("test-password"), "finance")})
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

    class MalformedFirstAskClient(TestClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.ask_count = 0

        def post(self, url, *args, **kwargs):
            if url == "/ask":
                self.ask_count += 1
                if self.ask_count == 1:
                    if isinstance(malformed_body, bytes):
                        return Response(200, content=malformed_body)
                    return Response(200, json=malformed_body)
            return super().post(url, *args, **kwargs)

    monkeypatch.setattr("eval.benchmark_latency.TestClient", MalformedFirstAskClient)
    app = create_app(chunks=chunks, client_factory=FakeProvider, auth=auth)
    cases = (
        BenchmarkCase(
            "finance-malformed",
            "finance",
            "How do I submit an expense reimbursement?",
            True,
        ),
        BenchmarkCase(
            "finance-valid-after-malformed",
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

    assert report["request_count"] == 2
    assert report["measured_request_count"] == 2
    assert report["failure_count"] == 1
    assert report["failures"][0]["sample_id"] == "finance-malformed"
    assert report["samples"][0]["found"] is None
    assert report["samples"][0]["latency_ms"] is not None
    assert report["samples"][1]["failure"] is None
    assert report["samples"][1]["found"] is True
    assert "private response contents" not in json.dumps(report)


def test_missing_role_credentials_remain_visible_as_sample_failures(tmp_path):
    class NoProvider:
        def generate(self, _prompt):
            raise AssertionError("the model must not be called")

    users = {"alice": ("test-password", "finance")}
    auth = TokenAuth(secret=SECRET, users={"alice": (hashed("test-password"), "finance")})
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
        client_factory=NoProvider,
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
