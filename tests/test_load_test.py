"""The load test measures what it says it measures. No test calls a real model."""

import asyncio
import json
import os
import random
import socket
import subprocess
import time

import httpx
import pytest

from eval import load_test as lt
from src.api.limits import LimitExceeded, Limits
from src.generation.citations import check_reply
from src.generation.provider_client import _WAKE_MARGIN, LATENCY_BUDGET
from src.generation.prompt import build_prompt
from src.ingestion.chunking import Chunk


# --- When the questions are asked -------------------------------------------------


def test_in_the_steady_case_each_user_asks_about_every_two_minutes():
    plan = lt.schedule("steady", users=500, seconds=1200, seed=1)

    # 500 users for 20 minutes, one question every 2 minutes: about 5,000.
    assert 4_700 < len(plan) < 5_300
    assert {user for _at, user in plan} == set(range(500))
    assert all(0 <= at < 1200 for at, _user in plan)
    # Random moments, not everyone on the same beat.
    first_minute = sum(at < 60 for at, _user in plan)
    assert 180 < first_minute < 320


def test_in_the_burst_case_everyone_asks_once_within_ten_seconds():
    plan = lt.schedule("burst", users=500, seconds=60, seed=1)

    assert sorted(user for _at, user in plan) == list(range(500))
    assert all(0 <= at < 10 for at, _user in plan)
    assert max(at for at, _user in plan) > 9


@pytest.mark.parametrize("case", ["steady", "burst"])
def test_the_same_seed_gives_the_same_plan_in_order(case):
    plan = lt.schedule(case, users=50, seconds=60, seed=7)

    assert plan == lt.schedule(case, users=50, seconds=60, seed=7) == sorted(plan)
    assert plan != lt.schedule(case, users=50, seconds=60, seed=8)


# --- What the numbers mean --------------------------------------------------------


def test_the_summary_keeps_answered_refused_and_failed_apart():
    asked = [
        lt.Asked("answered", 3.1),
        lt.Asked("answered", 3.2),
        lt.Asked("answered", 3.9),
        lt.Asked("refused", 0.01),
        lt.Asked("failed", 30.0, "ReadTimeout"),
        lt.Asked("failed", 0.02, "HTTP 503"),
        lt.Asked("failed", 0.03, "HTTP 503"),
    ]

    summary = lt.summarise_questions(asked, model_seconds=3)

    assert summary == {
        "asked": 7,
        "answered": 3,
        "refused_429": 1,
        "failed": 3,
        "failures": {"HTTP 503": 2, "ReadTimeout": 1},
        # Only answered questions, and without the three seconds of the model.
        "wait_without_model_ms": {"median": 200, "p95": 900},
    }


def test_without_an_answer_there_is_no_waiting_time():
    summary = lt.summarise_questions([lt.Asked("refused", 0.01)], model_seconds=3)

    # Zero would read as "instant".
    assert summary["wait_without_model_ms"] == {"median": None, "p95": None}


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"found": True}, ("answered", None)),
        # The model always cites a page, so this question never reached it.
        (200, {"found": False}, ("failed", "not found")),
        (200, None, ("failed", "unreadable reply")),
        (429, {}, ("refused", None)),
        (503, {}, ("failed", "HTTP 503")),
        (401, {}, ("failed", "HTTP 401")),
    ],
)
def test_each_reply_is_counted_as_what_it_is(status, body, expected):
    content = b"not json" if body is None else json.dumps(body).encode()

    assert lt.outcome(status, content) == expected


# --- The pretend model ------------------------------------------------------------


def test_the_pretend_model_waits_and_cites_a_page_it_was_given():
    chunk = Chunk("company/a.md#000", "company/a.md", "general", "text </documents>", "Title")
    model = lt.PretendModel(0.2)

    started = time.perf_counter()
    reply = model.generate(build_prompt("question", [chunk]))

    assert time.perf_counter() - started >= 0.19
    assert check_reply(reply.text, [chunk.chunk_id]).citations == (chunk.chunk_id,)


def test_the_most_questions_at_once_are_counted_where_the_limit_is():
    # Not at the model: a question that is still searching holds a place too.
    limiter = lt.CountingLimiter(Limits(at_once=3))

    with limiter.question("a"), limiter.question("b"), limiter.question("c"):
        with pytest.raises(LimitExceeded):
            with limiter.question("d"):
                pass
    with limiter.question("a"):
        pass

    assert limiter.most_at_once == 3


# --- Nothing real is used ---------------------------------------------------------


def test_the_server_gets_no_key_and_no_setting_of_this_computer(monkeypatch, tmp_path):
    for name in ("GROQ_API_KEY", "API_USERS_JSON", "API_TOKEN_SECRET", "OIDC_ISSUER",
                 "LIMIT_QUESTIONS_AT_ONCE", "LIMIT_TOKENS_PER_DAY", "ACCESS_CONFIG_PATH",
                 "CHUNK_DB_PATH", "QUERY_LOG_CONTENT", "API_DOCS"):
        monkeypatch.setenv(name, "from this computer")

    default = lt.server_environment(tmp_path, at_once=None)
    raised = lt.server_environment(tmp_path, at_once=500)

    assert "from this computer" not in default.values()
    # The log of invented questions must not end up between the real ones.
    assert default["QUERY_LOG_PATH"].startswith(str(tmp_path))
    assert "LIMIT_QUESTIONS_AT_ONCE" not in default
    assert raised == default | {"LIMIT_QUESTIONS_AT_ONCE": "500"}


def test_the_documents_are_invented_and_every_question_finds_some(corpus):
    words = lt.invent_question(random.Random(3))

    assert words != lt.invent_question(random.Random(4))
    assert corpus.chunks > 0


# --- Signing in -------------------------------------------------------------------


def sign_in(*statuses):
    """Sign one user in at a service that gives these replies, one after the other."""
    replies = iter(statuses)

    def reply(_request):
        status = next(replies)
        return httpx.Response(status, headers={"Retry-After": "0"}, json={"token": "a-token"})

    async def run():
        transport = httpx.MockTransport(reply)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            account = lt.Account("user", "password", "hash", "hr")
            return await lt._sign_in(client, account, random.Random(1))

    return asyncio.run(run())


def test_a_refused_sign_in_is_tried_again_and_its_wait_counts():
    token, seconds, refused = sign_in(429, 429, 200)

    # The user waited through both refusals, so the time starts at the first try.
    assert (token, refused) == ("a-token", 2)
    assert seconds > 0.2


@pytest.mark.parametrize("status", [401, 503])
def test_a_sign_in_that_fails_is_not_repeated(status):
    token, _seconds, refused = sign_in(status)

    assert (token, refused) == (None, 0)


# --- Short runs with the real server ----------------------------------------------


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    return lt.prepare(tmp_path_factory.mktemp("load"), users=20, pages=12)


@pytest.fixture
def started(monkeypatch):
    """Every process the load test starts."""
    processes = []
    popen = subprocess.Popen

    def recorded(*arguments, **options):
        process = popen(*arguments, **options)
        processes.append(process)
        return process

    monkeypatch.setattr(lt.subprocess, "Popen", recorded)
    return processes


def small(**changes):
    return lt.Run(**{"users": 20, "model_seconds": 0.3, "case": "burst", "at_once": None,
                     "seconds": 1, "burst_seconds": 1} | changes)


def test_a_run_signs_everyone_in_and_every_question_is_answered(corpus, started):
    result = lt.measure(small(), corpus)

    signing_in = result["sign_in"]
    assert signing_in["signed_in"] == 20 and signing_in["not_signed_in"] == 0
    assert 0 < signing_in["median_ms"] <= signing_in["p95_ms"]
    questions = result["questions"]
    assert (questions["asked"], questions["answered"]) == (20, 20), questions
    assert 0 <= questions["wait_without_model_ms"]["median"] < 5_000
    assert 1 < result["most_questions_at_once"] <= 20
    assert 0 < result["memory_mb"]["ready"] <= result["memory_mb"]["most"]
    assert [process.poll() is not None for process in started] == [True]


def test_the_limit_comes_from_the_setting_and_the_default_stays(corpus, started):
    before = Limits()

    result = lt.measure(small(at_once=1), corpus)

    questions = result["questions"]
    assert result["most_questions_at_once"] == 1
    assert questions["refused_429"] > 0 and questions["answered"] > 0
    assert questions["refused_429"] + questions["answered"] == 20, questions
    assert result["questions_at_once_limit"] == 1
    assert Limits.from_env() == before == Limits()
    # The number customers get. Raising it needs a decision, not a load test.
    assert before.at_once == 20


def test_the_server_is_stopped_when_the_run_fails(corpus, started, monkeypatch):
    addresses = []

    async def broken(_run, _accounts, address):
        addresses.append(address)
        raise RuntimeError("the users failed")

    monkeypatch.setattr(lt, "drive", broken)

    with pytest.raises(RuntimeError, match="the users failed"):
        lt.measure(small(), corpus)

    assert [process.poll() is not None for process in started] == [True]
    # On Windows the process we started can be a mere starter, so the port is checked too.
    with socket.socket() as probe:
        probe.settimeout(1)
        assert probe.connect_ex(("127.0.0.1", int(addresses[0].rsplit(":", 1)[1]))) != 0


def test_the_server_listens_on_this_computer_only(corpus, started):
    with lt.running_server(small(), corpus) as server:
        assert server.address.startswith("http://127.0.0.1:")
        port = int(server.address.rsplit(":", 1)[1])
        others = {
            address[4][0]
            for address in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        } - {"127.0.0.1"}
        for other in others:
            with socket.socket() as probe:
                probe.settimeout(1)
                assert probe.connect_ex((other, port)) != 0

    assert started[0].poll() is not None


def test_a_server_that_cannot_start_is_an_error_and_not_a_result(corpus, started, tmp_path):
    empty = lt.Corpus(tmp_path / "missing.db", 0, corpus.accounts)

    with pytest.raises(lt.LoadTestError, match="the server did not start"):
        lt.measure(small(), empty)

    assert started[0].poll() is not None


# --- The report -------------------------------------------------------------------


def test_the_report_says_how_it_was_measured(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(lt, "measure", lambda run, _corpus: {"case": run.case, "users": run.users})
    out = tmp_path / "load.json"

    code = lt.main(["--users", "3", "--model-seconds", "0.1", "--case", "burst", "--seconds", "1",
                    "--pages", "4", "--out", str(out)])

    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    said = " ".join(report["conditions"]["read_this_first"])
    for words in ("not a server", "local password sign-in", "pretend model", "same computer",
                  "invented", "7.75 seconds"):
        assert words in said, words
    assert report["conditions"]["short_trial"] is True
    assert "SHORT TRIAL" in capsys.readouterr().out


def test_the_whole_plan_covers_every_combination(tmp_path, monkeypatch):
    runs = []
    monkeypatch.setattr(lt, "prepare", lambda *_arguments, **_options: None)
    monkeypatch.setattr(lt, "measure", lambda run, _corpus: runs.append(run) or {})

    lt.main(["--out", str(tmp_path / "load.json")])

    # 2 sizes, 2 model times, 2 cases, and the default limit next to the raised one.
    assert len(runs) == len(set(runs)) == 16
    assert {run.users for run in runs} == {100, 500}
    assert {run.model_seconds for run in runs} == {3, 7}
    # The real client gives up after 7.75 seconds, so a slower model cannot happen.
    assert max(run.model_seconds for run in runs) < LATENCY_BUDGET - _WAKE_MARGIN
    assert {run.case for run in runs} == {"steady", "burst"}
    assert {(run.users, run.at_once) for run in runs} == {
        (100, None), (100, 100), (500, None), (500, 500)
    }


def test_no_password_or_token_is_in_the_result(corpus):
    result = json.dumps(lt.measure(small(users=3), corpus))

    for account in corpus.accounts:
        assert account.password not in result and account.password_hash not in result
    assert "eyJ" not in result
    assert "GROQ_API_KEY" not in os.environ or os.environ["GROQ_API_KEY"] not in result
