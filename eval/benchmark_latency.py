"""Bounded end-to-end latency benchmark for the local FastAPI application.

Run from the repository root with ``python -m eval.benchmark_latency``. The API
credentials, model settings, and chunk database are read from their normal environment
variables; none of them are included in the report. Exit codes: 0 means every case went as
planned and NFR-01 was met, 1 means a failure or an answer that came too late, 2 means the
benchmark could not start.
"""

from __future__ import annotations

import json
import math
import os
import platform
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from fastapi.testclient import TestClient

from eval.source import digest, documents_of, source_of
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.generation.model_client import model_client
from src.generation.provider_client import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT


@dataclass(frozen=True)
class BenchmarkCase:
    sample_id: str
    role: str
    question: str
    answerable: bool


# Four role-specific pairs make the small live run bounded and include both paths.
BENCHMARK_CASES = (
    BenchmarkCase(
        "new-hire-onboarding",
        "new_hire",
        "Where can a new hire find the onboarding process?",
        True,
    ),
    BenchmarkCase(
        "new-hire-unanswerable",
        "new_hire",
        "What is the Quasarflux lunar hotel stipend?",
        False,
    ),
    BenchmarkCase(
        "hr-parental-leave",
        "hr",
        "What parental leave support is available to employees?",
        True,
    ),
    BenchmarkCase(
        "hr-unanswerable",
        "hr",
        "How do I apply for a teleport permit to Mars?",
        False,
    ),
    BenchmarkCase(
        "finance-expenses",
        "finance",
        "How do I submit an expense reimbursement?",
        True,
    ),
    BenchmarkCase(
        "finance-unanswerable",
        "finance",
        "What tax applies to a zero-gravity lunar lunch?",
        False,
    ),
    BenchmarkCase(
        "engineer-deployment",
        "engineer",
        "How should an engineer deploy an application to production?",
        True,
    ),
    BenchmarkCase(
        "engineer-unanswerable",
        "engineer",
        "What is the procedure for repairing a warp drive?",
        False,
    ),
)


def percentile(values: Sequence[float], percentile_value: float) -> float | None:
    """Return a nearest-rank percentile, or None when no request was timed."""
    if not 0 < percentile_value <= 100:
        raise ValueError("percentile must be greater than 0 and at most 100")
    if not values:
        return None
    ordered = sorted(values)
    rank = math.ceil(percentile_value / 100 * len(ordered))
    return float(ordered[rank - 1])


# NFR-01, in milliseconds.
P95_LIMIT_MS = 8_000
SLOWEST_LIMIT_MS = 10_000


def response_time(samples: Sequence[dict]) -> dict:
    """Compare the times with NFR-01. Nothing measured means not met."""
    timed = [sample for sample in samples if sample["latency_ms"] is not None]
    # An error is often quick, so it must not hide a slow answer.
    p95 = percentile([s["latency_ms"] for s in timed if s["status_code"] == 200], 95)
    slowest = max((s["latency_ms"] for s in timed), default=None)
    return {
        "p95_of_answers_ms": p95,
        "p95_limit_ms": P95_LIMIT_MS,
        "slowest_ms": slowest,
        "slowest_limit_ms": SLOWEST_LIMIT_MS,
        "met": p95 is not None and p95 <= P95_LIMIT_MS and slowest <= SLOWEST_LIMIT_MS,
    }


def _read_usage(path: Path) -> dict:
    if not path.is_file():
        return {
            "query_log_event_count": 0,
            "prompt_tokens": None,
            "completion_tokens": None,
            "usage_log_error": "query log was not created",
        }

    try:
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        if any(not isinstance(event, dict) for event in events):
            raise ValueError("query log event is not an object")
        # The same file also records sign-ins, which are not part of the measurement.
        events = [event for event in events if event.get("event", "question") == "question"]
        prompt_values = [
            event["prompt_tokens"]
            for event in events
            if type(event.get("prompt_tokens")) is int
        ]
        completion_values = [
            event["completion_tokens"]
            for event in events
            if type(event.get("completion_tokens")) is int
        ]
    except (OSError, ValueError, TypeError):
        return {
            "query_log_event_count": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "usage_log_error": "query log could not be read completely",
        }

    return {
        "query_log_event_count": len(events),
        "prompt_tokens": sum(prompt_values) if prompt_values else None,
        "completion_tokens": sum(completion_values) if completion_values else None,
        "prompt_token_observations": len(prompt_values),
        "completion_token_observations": len(completion_values),
        "usage_log_error": None,
    }


def run_benchmark(
    app,
    users: Mapping[str, tuple[str, str]],
    cases: Sequence[BenchmarkCase] = BENCHMARK_CASES,
    *,
    query_log_path: Path,
    provider_call_count: Callable[[], int],
) -> dict:
    """Time one sequential API request per case and retain every failure."""
    previous_log_path = os.environ.get("QUERY_LOG_PATH")
    previous_content_logging = os.environ.get("QUERY_LOG_CONTENT")
    os.environ["QUERY_LOG_PATH"] = str(query_log_path)
    # Keep benchmark questions and answers out of the query log.
    os.environ["QUERY_LOG_CONTENT"] = "0"

    samples = []
    request_count = 0
    role_accounts = {}
    for username, (password, role) in users.items():
        role_accounts.setdefault(role, (username, password))

    try:
        with TestClient(app) as client:
            health = client.get("/health")
            if health.status_code != 200:
                for case in cases:
                    samples.append(
                        {
                            "sample_id": case.sample_id,
                            "role": case.role,
                            "expected_found": case.answerable,
                            "status_code": health.status_code,
                            "found": None,
                            "latency_ms": None,
                            "failure": f"API health check failed (HTTP {health.status_code})",
                        }
                    )
            else:
                tokens = {}
                login_failures = {}
                for role in sorted({case.role for case in cases}):
                    account = role_accounts.get(role)
                    if account is None:
                        login_failures[role] = "no configured account for role"
                        continue
                    username, password = account
                    try:
                        login = client.post(
                            "/auth/login",
                            json={"username": username, "password": password},
                        )
                    except Exception as error:
                        login_failures[role] = f"login request failed ({type(error).__name__})"
                        continue
                    if login.status_code != 200:
                        login_failures[role] = f"login failed (HTTP {login.status_code})"
                        continue
                    try:
                        tokens[role] = login.json()["token"]
                    except (ValueError, KeyError, TypeError):
                        login_failures[role] = "login returned an invalid response"

                for case in cases:
                    if case.role in login_failures:
                        samples.append(
                            {
                                "sample_id": case.sample_id,
                                "role": case.role,
                                "expected_found": case.answerable,
                                "status_code": None,
                                "found": None,
                                "latency_ms": None,
                                "failure": login_failures[case.role],
                            }
                        )
                        continue

                    started = perf_counter()
                    request_count += 1
                    try:
                        response = client.post(
                            "/ask",
                            json={"question": case.question},
                            headers={"Authorization": f"Bearer {tokens[case.role]}"},
                        )
                        elapsed_ms = round((perf_counter() - started) * 1000, 3)
                    except Exception as error:
                        elapsed_ms = round((perf_counter() - started) * 1000, 3)
                        samples.append(
                            {
                                "sample_id": case.sample_id,
                                "role": case.role,
                                "expected_found": case.answerable,
                                "status_code": None,
                                "found": None,
                                "latency_ms": elapsed_ms,
                                "failure": f"ask request failed ({type(error).__name__})",
                            }
                        )
                        continue

                    failure = None
                    found = None
                    if response.status_code != 200:
                        failure = f"ask failed (HTTP {response.status_code})"
                    else:
                        try:
                            body = response.json()
                        except (ValueError, TypeError):
                            failure = "ask returned invalid JSON"
                        else:
                            if not isinstance(body, dict):
                                failure = "ask returned a non-object JSON response"
                            else:
                                candidate = body.get("found")
                                if type(candidate) is bool:
                                    found = candidate
                                else:
                                    failure = "ask response omitted a boolean found value"
                        if failure is None and found is not case.answerable:
                            failure = "answerability did not match the benchmark case"

                    samples.append(
                        {
                            "sample_id": case.sample_id,
                            "role": case.role,
                            "expected_found": case.answerable,
                            "status_code": response.status_code,
                            "found": found,
                            "latency_ms": elapsed_ms,
                            "failure": failure,
                        }
                    )
    finally:
        if previous_log_path is None:
            os.environ.pop("QUERY_LOG_PATH", None)
        else:
            os.environ["QUERY_LOG_PATH"] = previous_log_path
        if previous_content_logging is None:
            os.environ.pop("QUERY_LOG_CONTENT", None)
        else:
            os.environ["QUERY_LOG_CONTENT"] = previous_content_logging

    failures = [
        {"sample_id": sample["sample_id"], "reason": sample["failure"]}
        for sample in samples
        if sample["failure"] is not None
    ]
    latencies = [
        sample["latency_ms"]
        for sample in samples
        if sample["latency_ms"] is not None
    ]
    usage = _read_usage(query_log_path)
    if (
        usage["query_log_event_count"] is not None
        and usage["query_log_event_count"] != request_count
    ):
        usage["usage_log_error"] = (
            f"expected {request_count} query-log events, got "
            f"{usage['query_log_event_count']}"
        )
    sdk_attempts = DEFAULT_MAX_RETRIES + 1
    llm_invocations = provider_call_count()

    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "sample_count": len(cases),
        "request_count": request_count,
        "measured_request_count": len(latencies),
        "p50_ms": percentile(latencies, 50),
        "p95_ms": percentile(latencies, 95),
        "nfr_01": response_time(samples),
        "failure_count": len(failures),
        "failures": failures,
        "samples": samples,
        "llm_invocations": llm_invocations,
        "provider_http_attempt_upper_bound": llm_invocations * sdk_attempts,
        **usage,
        "measurement_conditions": {
            "measurement": "FastAPI TestClient in-process ASGI requests",
            "included": "Bearer verification, retrieval, generation, and the wait for the provider",
            "excluded": "API server startup and network between an external client and the API",
            "percentile_method": "nearest rank; failed timed requests remain in the distribution",
            "p95_interpretation": (
                "Eight samples make nearest-rank p95 equal the maximum; treat it as exploratory."
            ),
            "sequential_requests": True,
            "warmup_ask_requests": 0,
            "client_configuration": {
                "timeout_per_attempt_s": DEFAULT_TIMEOUT,
                "timeout_semantics": "SDK timeout is not a total API wall-clock deadline",
                "max_retries": DEFAULT_MAX_RETRIES,
                "max_attempts_per_llm_invocation": sdk_attempts,
                "timeout_times_attempts_s": DEFAULT_TIMEOUT * sdk_attempts,
                "retry_delay_note": (
                    "The timeout product excludes the SDK's own waits between attempts."
                ),
            },
            "maximum_live_api_requests": len(cases),
            "maximum_live_provider_http_attempts": len(cases) * sdk_attempts,
        },
    }


def _load_users() -> dict[str, tuple[str, str]]:
    try:
        configured = json.loads(os.environ["API_USERS_JSON"])
        if not isinstance(configured, dict):
            raise ValueError("user config must be an object")
        # The service only holds hashes, so the benchmark needs the passwords separately.
        passwords = json.loads(os.environ["BENCHMARK_PASSWORDS_JSON"])
        return {
            username: (passwords[username], entry["role"])
            for username, entry in configured.items()
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("API_USERS_JSON or BENCHMARK_PASSWORDS_JSON is missing or invalid") from None


def main() -> int:
    missing = [
        name
        for name in (
            "API_TOKEN_SECRET", "API_LOCAL_ACCOUNTS", "API_USERS_JSON",
            "BENCHMARK_PASSWORDS_JSON",
        )
        if not os.environ.get(name)
    ]
    database = Path(os.environ.get("CHUNK_DB_PATH", "data/chunks.db"))
    if not database.is_file():
        missing.append("CHUNK_DB_PATH (chunk database does not exist)")
    try:
        # The service's own choice, so the speed is that of the model people use.
        client = model_client()
    except ValueError as error:
        # Written by us, and it never shows a key or an address.
        missing.append(str(error))
    if missing:
        print(json.dumps({"live_benchmark_blocked": missing}, indent=2))
        return 2

    try:
        users = _load_users()
        auth = TokenAuth.from_env()
        store = ChunkStore(database)
        try:
            chunk_count = store.count()
            documents = documents_of(store.get_chunks(KNOWN_DEPARTMENTS))
        finally:
            store.close()
        if chunk_count == 0:
            raise ValueError("chunk database is empty")
    except (OSError, ValueError):
        print(json.dumps({"live_benchmark_blocked": ["invalid API or corpus configuration"]}, indent=2))
        return 2

    invocations = [0]

    class CountingClient:
        def generate(self, prompt):
            invocations[0] += 1
            return client.generate(prompt)

    app = create_app(
        db_path=str(database),
        auth=auth,
        client_factory=CountingClient,
    )
    with tempfile.TemporaryDirectory(prefix="rag-latency-") as temporary:
        report = run_benchmark(
            app,
            users,
            BENCHMARK_CASES,
            query_log_path=Path(temporary) / "queries.jsonl",
            provider_call_count=lambda: invocations[0],
        )
    report["measurement_conditions"]["client_configuration"]["model"] = client.model
    report["measurement_conditions"]["corpus_chunk_count"] = chunk_count
    report["measurement_conditions"]["python"] = sys.version.split()[0]
    report["measurement_conditions"]["platform"] = platform.platform()
    report["measurement_conditions"]["configured_corpus"] = database.name
    cases = json.dumps([asdict(case) for case in BENCHMARK_CASES]).encode()
    report["source"] = source_of(models={"answering": client.model})
    report["source"]["question_sets"] = {"benchmark cases": digest(cases)}
    report["source"]["documents"] = documents
    print(json.dumps(report, indent=2, allow_nan=False))
    failed = report["failure_count"] or report["usage_log_error"]
    return 1 if failed or not report["nfr_01"]["met"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
