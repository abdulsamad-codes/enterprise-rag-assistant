"""Request size and usage limits (FR-19)."""

import asyncio
import threading

import pytest
from fastapi.testclient import TestClient

from src.api.app import MAX_QUESTION_LENGTH, create_app
from src.api.auth import TokenAuth
from src.api.limits import MAX_BODY_BYTES, UNREPORTED_TOKENS, BodyLimit, LimitExceeded, Limits, UsageLimiter
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_reply

MIDNIGHT = 86_400 * 20_000


class Clock:
    def __init__(self, now=MIDNIGHT + 3600.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


def limiter(clock, **changes):
    return UsageLimiter(Limits(**changes), clock=clock)


def ask(limits, user="alice", tokens=0):
    with limits.question(user) as usage:
        usage.add(tokens, 0)


# --- questions per minute ---


def test_questions_per_minute_are_limited_and_free_up_again(clock):
    limits = limiter(clock, per_minute=3)
    for _ in range(3):
        ask(limits)
        clock.now += 10
    with pytest.raises(LimitExceeded) as refused:
        ask(limits)
    # The first question was 30 seconds ago, so its place frees up in 30 more.
    assert refused.value.retry_after == 30

    clock.now += 30
    ask(limits)
    with pytest.raises(LimitExceeded):
        ask(limits)


def test_one_user_does_not_use_up_another_users_questions(clock):
    limits = limiter(clock, per_minute=1)
    ask(limits, "alice")
    ask(limits, "bob")


def test_refused_questions_do_not_extend_the_wait(clock):
    limits = limiter(clock, per_minute=1)
    ask(limits)
    for _ in range(59):
        clock.now += 1
        with pytest.raises(LimitExceeded):
            ask(limits)
    clock.now += 1
    ask(limits)


# --- questions at once ---


def test_simultaneous_questions_are_limited_per_user(clock):
    limits = limiter(clock, at_once_per_user=2)
    with limits.question("alice"), limits.question("alice"):
        with pytest.raises(LimitExceeded) as refused:
            ask(limits, "alice")
        assert refused.value.retry_after >= 1
        ask(limits, "bob")
    ask(limits, "alice")


def test_simultaneous_questions_are_limited_in_total(clock):
    limits = limiter(clock, at_once=2)
    with limits.question("alice"), limits.question("bob"):
        with pytest.raises(LimitExceeded):
            ask(limits, "carol")
    ask(limits, "carol")


def test_a_failed_question_gives_its_place_back(clock):
    limits = limiter(clock, at_once=1, at_once_per_user=1)
    with pytest.raises(RuntimeError):
        with limits.question("alice"):
            raise RuntimeError("provider failed")
    ask(limits, "alice")


def test_limits_hold_when_many_threads_ask_together(clock):
    limits = limiter(clock, per_minute=1000, at_once=5, at_once_per_user=5)
    barrier, release, admitted = threading.Barrier(31), threading.Event(), []

    def work():
        barrier.wait()
        try:
            with limits.question("alice"):
                admitted.append(1)
                release.wait(5)
        except LimitExceeded:
            pass

    threads = [threading.Thread(target=work) for _ in range(30)]
    for thread in threads:
        thread.start()
    barrier.wait()
    # Refused threads end by themselves, so what is left are the admitted ones.
    for _ in range(500):
        if sum(thread.is_alive() for thread in threads) <= 5:
            break
        threading.Event().wait(0.01)
    release.set()
    for thread in threads:
        thread.join()
    assert len(admitted) == 5


# --- tokens per day ---


def test_daily_tokens_are_limited_per_user_until_midnight_utc(clock):
    limits = limiter(clock, tokens_per_day_per_user=100)
    ask(limits, "alice", tokens=100)
    with pytest.raises(LimitExceeded) as refused:
        ask(limits, "alice")
    assert refused.value.retry_after == 23 * 3600
    ask(limits, "bob")

    clock.now = MIDNIGHT + 86_400
    ask(limits, "alice")


def test_daily_tokens_are_limited_in_total(clock):
    limits = limiter(clock, tokens_per_day=100)
    ask(limits, "alice", tokens=60)
    ask(limits, "bob", tokens=60)
    with pytest.raises(LimitExceeded):
        ask(limits, "carol")


def test_prompt_and_answer_tokens_both_count(clock):
    limits = limiter(clock, tokens_per_day_per_user=100)
    with limits.question("alice") as usage:
        usage.add(50, 50)
    with pytest.raises(LimitExceeded):
        ask(limits, "alice")


@pytest.mark.parametrize("reported", [(None, None), (10, None), (None, 10)])
def test_an_unreported_count_is_not_free(clock, reported):
    # Otherwise a provider that stops reporting usage silently removes the limit.
    limits = limiter(clock, tokens_per_day_per_user=UNREPORTED_TOKENS)
    with limits.question("alice") as usage:
        usage.add(*reported)
    with pytest.raises(LimitExceeded):
        ask(limits, "alice")


# --- refusals ---


def test_only_the_first_refusal_in_a_minute_is_marked_for_the_log(clock):
    limits = limiter(clock, per_minute=1, tokens_per_day_per_user=10)
    ask(limits, tokens=10)
    first = []
    for _ in range(3):
        with pytest.raises(LimitExceeded) as refused:
            ask(limits)
        first.append(refused.value.first)
    assert first == [True, False, False]

    clock.now += 60
    with pytest.raises(LimitExceeded) as refused:
        ask(limits)
    assert refused.value.first


# --- configuration ---


def test_limits_can_be_configured(monkeypatch):
    monkeypatch.setenv("LIMIT_QUESTIONS_PER_MINUTE", "7")
    monkeypatch.setenv("LIMIT_TOKENS_PER_DAY", "123")
    limits = Limits.from_env()
    assert limits.per_minute == 7
    assert limits.tokens_per_day == 123
    assert limits.at_once == Limits().at_once


@pytest.mark.parametrize("value", ["0", "-1", "many", "", "1.5"])
def test_a_wrong_limit_stops_startup_and_names_the_setting(monkeypatch, value):
    monkeypatch.setenv("LIMIT_QUESTIONS_AT_ONCE", value)
    with pytest.raises(ValueError, match="LIMIT_QUESTIONS_AT_ONCE"):
        create_app(chunks=[])


# --- request size, below the web framework ---


def send(headers, messages):
    """Run BodyLimit alone. Returns the status, the body the app saw, and messages left unread."""
    seen, sent, waiting = [], [], list(messages)

    async def app(_scope, receive, reply):
        body, more = b"", True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        seen.append(body)
        await reply({"type": "http.response.start", "status": 200, "headers": []})
        await reply({"type": "http.response.body", "body": b""})

    async def receive():
        return waiting.pop(0)

    async def reply(message):
        sent.append(message)

    asyncio.run(BodyLimit(app)({"type": "http", "headers": headers}, receive, reply))
    return sent[0]["status"] if sent else None, seen, len(waiting)


def part(body, more=False):
    return {"type": "http.request", "body": body, "more_body": more}


def test_a_declared_oversized_body_is_refused_without_reading_it():
    size = str(MAX_BODY_BYTES + 1).encode()
    status, seen, unread = send([(b"content-length", size)], [part(b"x" * (MAX_BODY_BYTES + 1))])
    assert (status, seen, unread) == (413, [], 1)


def test_an_undeclared_oversized_body_is_refused_before_all_of_it_is_read():
    parts = [part(b"x" * 16_384, more=True)] * 100
    status, seen, unread = send([(b"transfer-encoding", b"chunked")], parts)
    assert (status, seen) == (413, [])
    assert unread == 95


def test_a_false_small_size_does_not_get_past_the_limit():
    status, seen, _ = send([(b"content-length", b"5")], [part(b"x" * (MAX_BODY_BYTES + 1))])
    assert (status, seen) == (413, [])


def test_a_body_at_the_limit_arrives_complete():
    half = b"x" * (MAX_BODY_BYTES // 2)
    status, seen, _ = send([], [part(half, more=True), part(half)])
    assert (status, seen) == (200, [half + half])


def test_a_client_that_leaves_early_is_not_processed():
    status, seen, _ = send([], [part(b"half", more=True), {"type": "http.disconnect"}])
    assert (status, seen) == (None, [])


# --- through the API ---


@pytest.fixture
def events(monkeypatch):
    recorded = []

    class CapturingLogger:
        def record(self, **event):
            recorded.append(event)

        def record_sign_in(self, **_event):
            pass

        def wait_until_stored(self):
            pass

        def is_working(self):
            return True

        def close(self):
            pass

    monkeypatch.setattr("src.api.app.QueryLogger", lambda **_kwargs: CapturingLogger())
    return recorded


class Provider:
    def generate(self, _prompt):
        return Completion(model_reply("general/a.md#000"), 40, 10)


def api(client_factory=Provider, **changes):
    users = {name: (hashed("test-password"), "new_hire") for name in ("alice", "bob")}
    return TestClient(
        create_app(
            chunks=[Chunk("general/a.md#000", "general/a.md", "general", "holiday form")],
            auth=TokenAuth(secret="test-only-signing-secret-at-least-32-bytes", users=users),
            client_factory=client_factory,
            limits=Limits(**changes),
        )
    )


def headers(client, user="alice"):
    reply = client.post("/auth/login", json={"username": user, "password": "test-password"})
    return {"Authorization": "Bearer " + reply.json()["token"]}


def post(client, who, question="holiday"):
    return client.post("/ask", json={"question": question}, headers=who)


def test_the_api_refuses_a_large_body_even_without_a_token():
    response = api().post("/ask", content=b"x" * (MAX_BODY_BYTES + 1))
    assert response.status_code == 413
    assert response.json() == {"detail": "request too large"}


def test_the_question_length_is_limited(events):
    client = api()
    who = headers(client)
    assert post(client, who, "holiday".ljust(MAX_QUESTION_LENGTH, "x")).status_code == 200
    assert post(client, who, "holiday".ljust(MAX_QUESTION_LENGTH + 1, "x")).status_code == 422


def test_the_api_refuses_too_many_questions_per_user(events):
    client = api(per_minute=1)
    alice, bob = headers(client), headers(client, "bob")
    assert post(client, alice).status_code == 200

    refused = post(client, alice)
    assert refused.status_code == 429
    assert refused.json() == {"detail": "too many questions, try again later"}
    assert 1 <= int(refused.headers["Retry-After"]) <= 60
    assert post(client, bob).status_code == 200


def test_signing_in_again_does_not_reset_the_limit(events):
    client = api(per_minute=1)
    assert post(client, headers(client)).status_code == 200
    assert post(client, headers(client)).status_code == 429


def test_tokens_used_by_an_answer_count_towards_the_daily_limit(events):
    client = api(tokens_per_day_per_user=50)
    who = headers(client)
    assert post(client, who).status_code == 200
    assert post(client, who).status_code == 429


def test_a_refused_question_never_reaches_the_model(events):
    calls = []

    class Counting(Provider):
        def generate(self, prompt):
            calls.append(prompt)
            return super().generate(prompt)

    client = api(Counting, per_minute=1)
    who = headers(client)
    post(client, who)
    post(client, who)
    assert len(calls) == 1


def test_refusals_are_logged_without_flooding_the_log(events):
    client = api(per_minute=1)
    who = headers(client)
    for _ in range(5):
        post(client, who)
    assert [event["status"] for event in events] == ["found", "limited"]


def test_provider_failures_give_the_place_back(events):
    class Failing:
        def generate(self, _prompt):
            raise RuntimeError("down")

    client = api(Failing, at_once=1, at_once_per_user=1)
    who = headers(client)
    assert [post(client, who).status_code for _ in range(3)] == [503, 503, 503]


def test_sign_in_and_health_work_while_questions_are_at_the_limit(events):
    entered, release = threading.Event(), threading.Event()

    class Slow(Provider):
        def generate(self, prompt):
            entered.set()
            release.wait(5)
            return super().generate(prompt)

    client = api(Slow, at_once=1)
    alice = headers(client)
    first = threading.Thread(target=post, args=(client, alice))
    first.start()
    try:
        assert entered.wait(5)
        bob = headers(client, "bob")
        assert post(client, bob).status_code == 429
        assert client.get("/health").status_code == 200
    finally:
        release.set()
        first.join()
