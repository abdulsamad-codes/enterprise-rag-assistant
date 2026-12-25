"""Who did what, when, and with what result (FR-18)."""

import json
import re

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.api.limits import MAX_FAILED_SIGN_INS, LimitExceeded, Limits, SignInLimiter
from src.core.query_log import QueryLogger, verify_log
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_reply

SECRET = "test-only-signing-secret-at-least-32-bytes"
CHUNK = "general/a.md#000"


def lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def path(tmp_path, monkeypatch):
    log = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(log))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    return log


def replying(*citations):
    class Provider:
        def generate(self, _prompt):
            return Completion(model_reply(*citations), 4, 2)

    return Provider


def api(provider=replying(CHUNK), **limits):
    return create_app(
        chunks=[Chunk(CHUNK, "general/a.md", "general", "holiday form")],
        auth=TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")}),
        client_factory=provider,
        limits=Limits(**limits),
    )


def sign_in(client, username="alice", password="test-password"):
    return client.post("/auth/login", json={"username": username, "password": password})


def ask(client, question="holiday"):
    token = sign_in(client).json()["token"]
    return client.post(
        "/ask", json={"question": question}, headers={"Authorization": f"Bearer {token}"}
    )


# --- questions ---


def test_a_question_is_recorded_with_its_user_and_request_id(path):
    with TestClient(api()) as client:
        response = ask(client)

    event = lines(path)[-1]
    assert event["event"] == "question"
    assert event["user"] == "alice"
    assert event["role"] == "new_hire"
    assert event["status"] == "found"
    assert event["request_id"] == response.headers["X-Request-ID"]
    assert event["timestamp"]


@pytest.mark.parametrize("provider", [replying(CHUNK, "finance/pay.md#001"), replying("finance/pay.md#001")])
def test_removed_citations_are_recorded(path, provider):
    with TestClient(api(provider)) as client:
        ask(client)

    event = lines(path)[-1]
    assert event["removed_citations"] == ["finance/pay.md#001"]
    assert event["removed_other"] == 0


def test_removed_text_that_is_not_an_id_is_counted_but_not_stored(path):
    # The model writes these, so a hostile page could use them to put its own or a user's
    # text into a log that promises not to hold any.
    invented = ["the salary is 5000", "a.md#000\nforged", "x" * 500 + "#000", "\u0430.md#000"]
    with TestClient(api(replying(CHUNK, *invented))) as client:
        ask(client)

    event = lines(path)[-1]
    assert event["removed_citations"] == []
    assert event["removed_other"] == 4
    assert "salary" not in path.read_text(encoding="utf-8")


def test_a_long_list_of_removed_citations_is_cut(path):
    with TestClient(api(replying(CHUNK, *[f"a.md#{n:03}" for n in range(100)]))) as client:
        ask(client)

    event = lines(path)[-1]
    assert len(event["removed_citations"]) == 20
    assert event["removed_other"] == 80


# --- sign-ins ---


def test_a_sign_in_is_recorded(path):
    with TestClient(api()) as client:
        response = sign_in(client)

    event, = lines(path)
    assert (event["event"], event["user"], event["status"]) == ("sign_in", "alice", "success")
    assert event["request_id"] == response.headers["X-Request-ID"]
    assert response.json()["token"] not in path.read_text(encoding="utf-8")


def test_a_failed_sign_in_is_recorded_without_the_password(path):
    with TestClient(api()) as client:
        assert sign_in(client, password="private-guess").status_code == 401

    event, = lines(path)
    assert (event["event"], event["user"], event["status"]) == ("sign_in", "alice", "failed")
    assert "private-guess" not in path.read_text(encoding="utf-8")


def test_an_unknown_name_is_not_stored(path):
    # People sometimes type their password into the name field.
    with TestClient(api()) as client:
        assert sign_in(client, username="my-real-password").status_code == 401

    event, = lines(path)
    assert (event["user"], event["status"]) == (None, "failed")
    assert "my-real-password" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("field", ["username", "password"])
def test_text_that_cannot_be_encoded_is_refused(path, field):
    with TestClient(api()) as client:
        response = client.post(
            "/auth/login",
            content=json.dumps({"username": "alice", "password": "x", field: "\ud800"}),
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422


def test_no_token_is_issued_when_the_sign_in_cannot_be_recorded(monkeypatch):
    class Broken:
        def record_sign_in(self, **_event):
            raise RuntimeError("Query log unavailable")

        def close(self):
            pass

    monkeypatch.setattr("src.api.app.QueryLogger", lambda **_kwargs: Broken())
    response = sign_in(TestClient(api()))
    assert response.status_code == 503
    assert response.json() == {"detail": "service unavailable"}


def test_password_guessing_is_stopped(path):
    with TestClient(api()) as client:
        for _ in range(MAX_FAILED_SIGN_INS):
            assert sign_in(client, password="wrong").status_code == 401
        # The right password must not work either, or a guess could still succeed.
        refused = [sign_in(client) for _ in range(3)]

    assert [response.status_code for response in refused] == [429] * 3
    assert int(refused[0].headers["Retry-After"]) >= 1
    assert [event["status"] for event in lines(path)].count("limited") == 1


def test_an_unknown_name_is_limited_exactly_like_a_real_one(path):
    # Otherwise the difference tells an attacker which names exist.
    with TestClient(api()) as client:
        for name in ("alice", "nobody"):
            replies = [sign_in(client, name, "wrong") for _ in range(MAX_FAILED_SIGN_INS + 1)]
            assert [reply.status_code for reply in replies] == [401] * MAX_FAILED_SIGN_INS + [429]


def test_overlong_sign_in_fields_are_refused(path):
    with TestClient(api()) as client:
        assert sign_in(client, username="x" * 257).status_code == 422
        assert sign_in(client, password="x" * 1025).status_code == 422


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def test_failed_sign_ins_are_forgotten_after_a_while():
    clock = Clock()
    limiter = SignInLimiter(clock=clock)
    for _ in range(MAX_FAILED_SIGN_INS):
        limiter.attempt("alice")
        clock.now += 60
    with pytest.raises(LimitExceeded) as refused:
        limiter.attempt("alice")
    limiter.attempt("bob")

    # Only the oldest failure has expired by then, so only one more attempt is allowed.
    clock.now += refused.value.retry_after
    limiter.attempt("alice")
    with pytest.raises(LimitExceeded):
        limiter.attempt("alice")


def test_a_successful_sign_in_clears_earlier_failures():
    limiter = SignInLimiter(clock=Clock())
    for _ in range(MAX_FAILED_SIGN_INS * 3):
        limiter.attempt("alice")
        limiter.succeeded("alice")


def test_names_from_old_attempts_do_not_fill_memory():
    clock = Clock()
    limiter = SignInLimiter(clock=clock)
    for number in range(2000):
        limiter.attempt(f"name{number}")
    clock.now += 3600
    limiter.attempt("alice")
    assert len(limiter._attempts) == 1


# --- request IDs ---


def test_every_response_has_its_own_request_id(path):
    with TestClient(api()) as client:
        replies = [client.get("/health"), client.get("/missing"), client.post("/ask", json={}),
                   client.post("/ask", content=b"x" * 70_000)]
    ids = [reply.headers["X-Request-ID"] for reply in replies]
    assert len(set(ids)) == 4
    assert all(re.fullmatch(r"[0-9a-f]{32}", value) for value in ids)


def test_a_caller_cannot_choose_the_request_id(path):
    with TestClient(api()) as client:
        response = client.get("/health", headers={"X-Request-ID": "chosen"})
    assert response.headers["X-Request-ID"] != "chosen"


# --- protection against changes ---


def write(path, count=3):
    logger = QueryLogger(path)
    for number in range(count):
        logger.record_sign_in(user=f"user{number}", status="success", request_id="r")
    logger.close()


def test_an_untouched_log_verifies_across_a_restart(tmp_path):
    log = tmp_path / "log.jsonl"
    write(log)
    write(log)
    assert verify_log([log]) == (6, None)


@pytest.mark.parametrize("change", [
    lambda rows: [rows[0].replace("user0", "userX"), *rows[1:]],
    lambda rows: [rows[0], rows[2]],
    lambda rows: [rows[1], rows[0], rows[2]],
    lambda rows: [rows[0], rows[0], *rows[1:]],
    lambda rows: [rows[0], "not json", *rows[1:]],
])
def test_a_changed_log_is_detected(tmp_path, change):
    log = tmp_path / "log.jsonl"
    write(log)
    rows = log.read_text(encoding="utf-8").splitlines()
    log.write_text("\n".join(change(rows)) + "\n", encoding="utf-8")
    assert verify_log([log])[1] is not None


def test_a_log_split_over_several_files_verifies_in_order(tmp_path):
    log, older = tmp_path / "log.jsonl", tmp_path / "log.jsonl.2026-01-01"
    write(log)
    log.rename(older)
    write(log)
    assert verify_log([older, log]) == (6, None)
    # A whole missing day must show, not only a missing line.
    write(log)
    log.rename(tmp_path / "log.jsonl.2026-01-02")
    write(log)
    assert verify_log([older, log])[1] is not None


def test_a_half_written_last_line_does_not_damage_the_next_one(tmp_path):
    log = tmp_path / "log.jsonl"
    write(log, 2)
    whole = log.read_text(encoding="utf-8")
    log.write_text(whole + '{"event": "sig', encoding="utf-8")
    write(log, 1)

    rows = log.read_text(encoding="utf-8").splitlines()
    assert json.loads(rows[-1])["user"] == "user0"
    # A crash is not a change by somebody. The piece is removed, and a record says so.
    assert json.loads(rows[-2])["event"] == "log_repaired"
    assert verify_log([log]) == (4, None)


def test_a_log_from_before_this_change_can_be_continued(tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text('{"role": "hr", "status": "found"}\n', encoding="utf-8")
    write(log)
    assert verify_log([log]) == (4, None)


def test_the_command_reports_the_result(tmp_path, capsys):
    log = tmp_path / "log.jsonl"
    write(log)
    assert cli.main(["verify-log", str(log)]) == 0
    assert "3 records" in capsys.readouterr().out

    log.write_text(log.read_text(encoding="utf-8").replace("user1", "userX"), encoding="utf-8")
    assert cli.main(["verify-log", str(log)]) == 1
    assert "before log.jsonl, line 3 was changed" in capsys.readouterr().err
    assert cli.main(["verify-log", str(tmp_path / "missing")]) == 1
