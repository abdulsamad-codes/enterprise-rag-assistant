"""An administrator ends all sign-ins of one person at once, without a restart (FR-17).

The example in these tests: Ali is fired at 10:00. The administrator, Sara, closes his account at
the company's provider and then ends his access here. From then on, nothing he has works.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib import import_module
from threading import Event

import pytest
from fastapi.testclient import TestClient

from src.api.app import StartupError, create_app
from src.api.auth import TokenAuth
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.test_anonymous_floods import FLOOD, MOST_LINES
from tests.test_company_sign_in import (
    FAILED,
    UI,
    NoProvider,
    begin,
    browser,
    come_back,
    events,
    redeem,
    ticket_of,
)
from tests.test_oidc import COOKIE_SECRET, Clock, Provider, new_client
from tests.test_page_sign_in import COOKIE as PAGE_COOKIE
from tests.test_page_sign_in import PAGE

SARA, OMAR = "sara-key-" + "s" * 40, "omar-key-" + "o" * 40
KEYS = {
    name: sha256(key.encode()).hexdigest()
    for name, key in (("sara", SARA), ("omar", OMAR))
}
PASSWORD = "test-password"
SECOND = timedelta(seconds=1)
# Seconds. Only a test that fails waits this long.
PATIENCE = 30


def part(name):
    # Imported by each test, so that every test fails by itself while the code is missing.
    return getattr(import_module("src.api.token_store"), name)


@pytest.fixture(autouse=True)
def log(tmp_path, monkeypatch):
    path = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(path))
    monkeypatch.setenv("API_ADMIN_KEYS_JSON", json.dumps(KEYS))
    return path


@pytest.fixture
def clock():
    made = Clock()
    # A little behind, because the tests move it forward and no token may come from the future.
    made.now -= timedelta(seconds=30)
    return made


@pytest.fixture
def provider():
    return Provider()


@pytest.fixture
def auth(clock):
    users = {"ali": (hashed(PASSWORD), "hr"), "bilal": (hashed(PASSWORD), "hr")}
    return TokenAuth(COOKIE_SECRET, users, now=clock, company_sign_in=True)


@pytest.fixture
def app(provider, clock, auth):
    return create_app(
        chunks=[Chunk("finance/a.md#000", "finance/a.md", "finance", "expense form")],
        client_factory=NoProvider,
        auth=auth,
        oidc=new_client(provider, clock),
        ui_url=UI,
    )


@pytest.fixture
def client(app):
    with browser(app) as started:
        yield started


def end(client, user, key=SARA, **more):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return client.post(
        "/admin/end-access", json={"user": user}, headers=headers, **more
    )


def ask(client, token):
    # No page matches, so the model is not needed.
    headers = {"Authorization": f"Bearer {token}"}
    return client.post(
        "/ask", json={"question": "holiday"}, headers=headers
    ).status_code


def log_in(client, name="ali", password=PASSWORD):
    return client.post("/auth/login", json={"username": name, "password": password})


def refused(auth, token):
    """Whether every use of the token is refused, so a cookie that holds it ends too."""
    for use in (auth.identify, auth.verify, auth.logout):
        with pytest.raises(ValueError):
            use(token)
    return True


# --- everything Ali has ends at once ---


def test_all_tokens_of_a_company_user_end_and_nobody_elses(client, auth):
    phone, laptop = auth.issue("ali-7", "finance"), auth.issue("ali-7", "finance")
    others = [
        auth.issue("bilal-8", "finance"),
        auth.issue("ali-77", "finance"),
        log_in(client).json()["token"],
    ]
    assert ask(client, phone) == ask(client, laptop) == 200

    reply = end(client, "oidc:ali-7")

    assert reply.status_code == 200
    assert reply.json() == {"user": "oidc:ali-7", "tokens": 2, "tickets": 0}
    assert ask(client, phone) == ask(client, laptop) == 401
    assert refused(auth, phone) and refused(auth, laptop)
    assert [ask(client, token) for token in others] == [200, 200, 200]


def test_all_tokens_of_a_local_user_end_and_nobody_elses(client, auth):
    tokens = [log_in(client).json()["token"] for _ in range(2)]
    # The same name at the company's provider is another person.
    others = [log_in(client, "bilal").json()["token"], auth.issue("ali", "finance")]

    assert end(client, "ali").json() == {"user": "ali", "tokens": 2, "tickets": 0}

    assert all(refused(auth, token) for token in tokens)
    assert [ask(client, token) for token in others] == [200, 200]


def test_an_unused_ticket_ends_too(client, provider, auth):
    provider.claims = {"sub": "ali-7"}
    ticket = ticket_of(come_back(client, provider))
    other = auth.issue_ticket("bilal-8", "finance")

    assert end(client, "oidc:ali-7").json()["tickets"] == 1

    assert redeem(client, ticket).status_code == 401
    assert redeem(client, other).status_code == 200


def test_expired_tokens_are_not_counted(client, auth, clock):
    clock.now -= timedelta(minutes=31)
    auth.issue("ali-7", "finance")
    clock.now += timedelta(minutes=31)

    assert end(client, "oidc:ali-7").json()["tokens"] == 0


def test_ending_twice_is_harmless(client, auth):
    auth.issue("ali-7", "finance")

    assert [end(client, "oidc:ali-7").json()["tokens"] for _ in range(2)] == [1, 0]


# --- the chat page, which keeps its token in a cookie ---


def sign_in_on_the_page(client, auth, company):
    """Sign in as the page does. Returns the reply and the user's name in the log."""
    if company:
        ticket = auth.issue_ticket("ali-7", "finance")
        reply = client.post("/auth/ticket", json={"ticket": ticket}, headers=PAGE)
        return reply, "oidc:ali-7"
    body = {"username": "ali", "password": PASSWORD}
    return client.post("/auth/login", json=body, headers=PAGE), "ali"


@pytest.mark.parametrize("company", [True, False], ids=["company", "local"])
def test_the_cookie_of_the_chat_page_ends_too(client, auth, company):
    reply, user = sign_in_on_the_page(client, auth, company)
    assert reply.status_code == 200 and PAGE_COOKIE in client.cookies
    assert client.get("/auth/me", headers=PAGE).status_code == 200

    assert end(client, user).json()["tokens"] == 1

    # The browser still has the cookie and sends it, but it is worth nothing.
    assert PAGE_COOKIE in client.cookies
    assert client.get("/auth/me", headers=PAGE).status_code == 401
    question = client.post("/ask", json={"question": "holiday"}, headers=PAGE)
    assert question.status_code == 401


@pytest.mark.parametrize("company", [True, False], ids=["company", "local"])
def test_access_that_ends_just_before_the_page_gets_its_cookie(
    client, auth, monkeypatch, company
):
    # The token exists, and the service is about to put it into the cookie.
    step = "issue" if company else "login"
    real = getattr(auth, step)

    def and_then_access_ends(*args):
        token = real(*args)
        auth.end_access("oidc:ali-7" if company else "ali")
        return token

    monkeypatch.setattr(auth, step, and_then_access_ends)

    reply, _user = sign_in_on_the_page(client, auth, company)

    assert reply.status_code == 401
    assert PAGE_COOKIE not in client.cookies


# --- a sign-in that was already on its way ---


def test_a_company_sign_in_that_began_before_gives_nothing(
    client, provider, clock, log
):
    # Ali pressed "sign in" at 9:59 and the provider sends him back at 10:01.
    provider.claims = {"sub": "ali-7"}
    state = begin(client, provider)
    clock.now += SECOND
    end(client, "oidc:ali-7")
    clock.now += SECOND

    reply = client.get("/auth/oidc/callback", params={"state": state, "code": "code-1"})

    assert reply.headers["Location"] == FAILED
    last = events(log)[-1]
    assert (last["event"], last["user"], last["status"], last["reason"]) == (
        "sign_in",
        "oidc:ali-7",
        "failed",
        "access_ended",
    )


def test_a_ticket_that_is_being_exchanged_gives_no_token(
    client, auth, clock, monkeypatch, log
):
    # Access ends after the ticket was used and before its token exists.
    ticket = auth.issue_ticket("ali-7", "finance")
    real = auth.redeem

    def and_then_access_ends(value):
        found = real(value)
        clock.now += SECOND
        auth.end_access("oidc:ali-7")
        clock.now += SECOND
        return found

    monkeypatch.setattr(auth, "redeem", and_then_access_ends)

    reply = redeem(client, ticket)

    assert reply.status_code == 401
    # The same as for a ticket that never existed.
    assert reply.json() == {"detail": "invalid or expired ticket"}
    assert auth.live_tokens() == 0
    assert (events(log)[-1]["user"], events(log)[-1]["reason"]) == (
        "oidc:ali-7",
        "access_ended",
    )


def test_a_ticket_exchanged_between_the_two_steps_gives_no_token(clock):
    # Tickets and tokens are ended one after the other. Here a ticket is used in between.
    class Tickets(part("InMemoryTicketStore")):
        def end_user(self, user, until):
            clock.now += SECOND
            exchange["since"] = auth.now()
            exchange["found"] = auth.redeem(ticket)
            clock.now += SECOND
            return super().end_user(user, until)

    exchange = {}
    auth = TokenAuth(
        COOKIE_SECRET, {}, now=clock, company_sign_in=True, tickets=Tickets(clock)
    )
    ticket = auth.issue_ticket("ali-7", "finance")
    clock.now += SECOND

    auth.end_access("oidc:ali-7")

    with pytest.raises(part("AccessEnded")):
        auth.issue(*exchange["found"], exchange["since"])


def test_a_password_check_that_is_running_gives_no_token(auth, monkeypatch):
    checking, ended = Event(), Event()

    def slow_check(_stored, _password):
        checking.set()
        assert ended.wait(PATIENCE)
        return True

    monkeypatch.setattr("src.api.auth.matches", slow_check)
    with ThreadPoolExecutor(1) as pool:
        login = pool.submit(auth.login, "ali", PASSWORD)
        assert checking.wait(PATIENCE)
        auth.end_access("ali")
        ended.set()

        assert login.result(PATIENCE) is None


# --- signing in again ---


def test_a_company_user_can_sign_in_again_and_gets_the_new_role(
    client, provider, clock, auth
):
    # Ali was not fired but moved from HR to finance. The provider decides, as always.
    provider.claims = {"sub": "ali-7"}
    old = auth.issue("ali-7", "hr")
    end(client, "oidc:ali-7")
    clock.now += SECOND

    token = redeem(client, ticket_of(come_back(client, provider))).json()["token"]

    assert ask(client, token) == 200
    assert auth.identify(token) == ("oidc:ali-7", "finance")
    assert refused(auth, old)


def test_a_local_account_stays_closed_until_the_next_start(client, auth, clock, log):
    # Local accounts are read only at a start, so here nobody else could stop him.
    end(client, "ali")
    clock.now += timedelta(days=7)

    right, wrong = log_in(client), log_in(client, password="another-password")

    # Nothing tells Ali that his password is still the right one.
    assert (right.status_code, right.json()) == (wrong.status_code, wrong.json())
    assert right.status_code == 401
    assert [(e["user"], e["status"]) for e in events(log)[-2:]] == [
        ("ali", "failed")
    ] * 2
    assert log_in(client, "bilal").status_code == 200


# --- who may do it ---


@pytest.mark.parametrize(
    "key", [None, "", "wrong", SARA[:-1], SARA + "x", KEYS["sara"], "sara"]
)
def test_nobody_without_a_key_can_end_access(client, auth, log, key):
    token = auth.issue("ali-7", "finance")
    before = log.read_bytes()

    assert end(client, "oidc:ali-7", key).status_code == 401

    assert ask(client, token) == 200
    assert b"access_ended" not in log.read_bytes().removeprefix(before)


def test_a_signed_in_person_is_not_an_administrator(client, auth):
    bilal, ali = auth.issue("bilal-8", "finance"), auth.issue("ali-7", "finance")

    assert end(client, "oidc:ali-7", bilal).status_code == 401
    assert ask(client, ali) == 200


def test_a_key_is_not_a_sign_in(client):
    assert ask(client, SARA) == 401


def test_a_key_in_a_cookie_does_not_count(client, auth):
    # A browser sends cookies along by itself, also when another website starts the request.
    ali = auth.issue("ali-7", "finance")
    for name in ("Authorization", "token", "session"):
        client.cookies.set(name, SARA)

    assert end(client, "oidc:ali-7", None).status_code == 401
    assert ask(client, ali) == 200


@pytest.mark.parametrize("setting", [None, ""])
def test_without_keys_the_address_does_not_exist(app, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("API_ADMIN_KEYS_JSON")
    else:
        monkeypatch.setenv("API_ADMIN_KEYS_JSON", setting)

    with browser(app) as client:
        found = end(client, "oidc:ali-7")
        nowhere = client.post("/admin/something-else", json={})
        without_body = client.post("/admin/end-access")

    # 422 for a missing body would show that the address is there.
    assert found.status_code == nowhere.status_code == without_body.status_code == 404
    assert found.json() == nowhere.json() == without_body.json()


HASH = KEYS["sara"]


@pytest.mark.parametrize(
    "setting",
    [
        "not json",
        "[]",
        "{}",
        f'"{HASH}"',
        json.dumps({"sara": SARA}),
        json.dumps({"sara": 7}),
        json.dumps({"sara": HASH[:-1]}),
        json.dumps({"sara": HASH + "\n"}),
        json.dumps({"": HASH}),
        json.dumps({"sara": HASH, "omar": HASH}),
    ],
    ids=[
        "text",
        "list",
        "empty",
        "string",
        "plain key",
        "number",
        "short",
        "line break",
        "no name",
        "one key for two",
    ],
)
def test_a_wrong_setting_stops_the_start_and_is_not_shown(app, monkeypatch, setting):
    monkeypatch.setenv("API_ADMIN_KEYS_JSON", setting)

    with pytest.raises(StartupError) as failure, TestClient(app):
        pass

    assert "API_ADMIN_KEYS_JSON" in str(failure.value)
    assert setting not in str(failure.value)
    assert SARA not in str(failure.value) and HASH[:-1] not in str(failure.value)


def test_a_short_key_is_refused_even_if_its_hash_is_in_the_setting(
    app, auth, monkeypatch
):
    # Somebody could write the hash of a password there, and that can be guessed.
    weak = {"sara": sha256(b"sara-2026").hexdigest()}
    monkeypatch.setenv("API_ADMIN_KEYS_JSON", json.dumps(weak))
    token = auth.issue("ali-7", "finance")

    with browser(app) as client:
        assert end(client, "oidc:ali-7", "sara-2026").status_code == 401
        assert ask(client, token) == 200


def test_the_command_makes_a_key_that_works(app, monkeypatch, capsys):
    from src import cli

    assert cli.main(["admin-key"]) == 0
    key, stored = (line.split()[-1] for line in capsys.readouterr().out.splitlines())
    assert cli.main(["admin-key"]) == 0
    assert key not in capsys.readouterr().out
    monkeypatch.setenv("API_ADMIN_KEYS_JSON", json.dumps({"sara": stored}))

    with browser(app) as client:
        assert end(client, "oidc:ali-7", key).status_code == 200


# --- the administrator's mistakes ---


@pytest.mark.parametrize("user", ["ali-7", "Ali", "ali ", "nobody"])
def test_an_unknown_local_name_is_reported_and_not_taken_for_success(
    client, auth, user, log
):
    # Without "oidc:" it is a local name. A quiet "0 ended" would leave Ali signed in.
    token = auth.issue("ali-7", "finance")

    reply = end(client, user)

    assert reply.status_code == 404
    assert "oidc:" in reply.json()["detail"]
    assert ask(client, token) == 200
    assert "access_ended" not in [event["event"] for event in events(log)]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"user": ""},
        {"user": 7},
        {"user": "x" * 600},
        {"user": "ali", "until": "tomorrow"},
    ],
)
def test_a_wrong_request_ends_nothing(client, auth, body):
    token = log_in(client).json()["token"]

    reply = client.post(
        "/admin/end-access", json=body, headers={"Authorization": f"Bearer {SARA}"}
    )

    assert reply.status_code == 422
    assert ask(client, token) == 200


# --- the audit log ---


def test_the_log_says_who_ended_whose_access(client, auth, log):
    auth.issue("ali-7", "finance")
    auth.issue_ticket("ali-7", "finance")

    reply = end(client, "oidc:ali-7", OMAR)

    event = events(log)[-1]
    del event["timestamp"], event["previous"]
    assert event == {
        "event": "access_ended",
        "request_id": reply.headers["X-Request-ID"],
        "admin": "omar",
        "user": "oidc:ali-7",
        "tokens": 1,
        "tickets": 1,
    }
    text = log.read_text(encoding="utf-8")
    assert OMAR not in text and KEYS["omar"] not in text


def test_access_ends_even_when_it_cannot_be_recorded(client, auth, monkeypatch):
    token = auth.issue("ali-7", "finance")

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("src.core.query_log.QueryLogger._add", broken)

    reply = end(client, "oidc:ali-7")

    # Sara sees an error and tries again, but Ali is already out.
    assert reply.status_code == 503
    assert "disk" not in reply.text
    assert refused(auth, token)


# --- wrong keys: visible in the log, but no way to fill the disk ---


def wrong_keys(log):
    return [e for e in events(log) if e.get("reason") == "invalid_admin_key"]


@pytest.mark.parametrize("key", [None, "guess-" + "g" * 40])
def test_a_wrong_key_is_recorded_without_the_key(client, log, key):
    reply = end(client, "oidc:ali-7", key)

    assert reply.status_code == 401
    (event,) = wrong_keys(log)
    del event["timestamp"], event["previous"]
    # Neither the key nor the name in the request: anybody can send both.
    assert event == {
        "event": "sign_in",
        "request_id": reply.headers["X-Request-ID"],
        "user": None,
        "status": "failed",
        "method": "admin",
        "reason": "invalid_admin_key",
    }


def test_a_flood_of_wrong_keys_writes_few_lines_and_the_exact_number(app, auth, log):
    token = auth.issue("ali-7", "finance")
    with browser(app) as client:
        replies = [end(client, "oidc:ali-7", "wrong").status_code for _ in range(FLOOD)]
        # The real administrator is not kept out, and that is recorded.
        assert end(client, "oidc:ali-7").json()["tokens"] == 1

    assert replies == [401] * FLOOD
    assert refused(auth, token)
    found = wrong_keys(log)
    # The flood may lie in two minutes of the clock.
    assert 1 <= len(found) <= 2 * MOST_LINES
    assert sum(1 + event.get("not_logged", 0) for event in found) == FLOOD
    assert {event["method"] for event in found} == {"admin"}
    assert [e["admin"] for e in events(log) if e["event"] == "access_ended"] == ["sara"]


def test_wrong_keys_and_failed_company_sign_ins_do_not_hide_each_other(app, log):
    with browser(app) as client:
        for _ in range(FLOOD):
            end(client, "oidc:ali-7", "wrong")
        redeem(client, "not-a-ticket")

    (ticket,) = [e for e in events(log) if e.get("reason") == "invalid_ticket"]
    assert ticket["method"] == "company" and "not_logged" not in ticket


def test_a_wrong_key_that_cannot_be_recorded_is_still_refused(
    client, auth, monkeypatch
):
    token = auth.issue("ali-7", "finance")

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("src.core.query_log.QueryLogger._add", broken)

    # As for a bad ticket: the caller sees that the service has a problem, and nothing ends.
    assert end(client, "oidc:ali-7", "wrong").status_code == 503
    assert auth.identify(token) == ("oidc:ali-7", "finance")


def test_without_keys_nothing_is_recorded(app, log, monkeypatch):
    monkeypatch.delenv("API_ADMIN_KEYS_JSON")

    with browser(app) as client:
        assert end(client, "oidc:ali-7", "wrong").status_code == 404

    assert wrong_keys(log) == []


# --- the stores: a PostgreSQL version must pass these too ---

STORES = ["InMemoryTokenStore", "InMemoryTicketStore"]


def entry(since, user="ali"):
    return part("Entry")(
        user, "hr", datetime.now(timezone.utc) + timedelta(minutes=5), since
    )


@pytest.mark.parametrize("name", STORES)
def test_a_store_refuses_only_sign_ins_that_began_before_the_end(name):
    store, ended = part(name)(), datetime.now(timezone.utc)
    store.add("old", entry(ended - SECOND))
    store.add("other", entry(ended - SECOND, "bilal"))

    assert store.end_user("ali", ended) == 1

    assert store.count() == 1
    # At exactly the same moment nobody knows which came first, so it is refused.
    for since in (ended - SECOND, ended, None):
        with pytest.raises(part("AccessEnded")):
            store.add("late", entry(since))
    store.add("bilal", entry(ended - SECOND, "bilal"))
    store.add("new", entry(ended + SECOND))
    assert store.count() == 3


@pytest.mark.parametrize("name", STORES)
def test_a_later_order_never_shortens_an_earlier_one(name):
    store, ended = part(name)(), datetime.now(timezone.utc)
    store.end_user("ali", ended)
    store.end_user("ali", ended - 10 * SECOND)

    with pytest.raises(part("AccessEnded")):
        store.add("late", entry(ended - SECOND))


@pytest.mark.parametrize("name", STORES)
def test_no_sign_in_slips_through_while_access_ends(name):
    # Old sign-ins keep arriving before, during and after the end. None of them may stay.
    for _ in range(20):
        store, ended = part(name)(), datetime.now(timezone.utc)
        arriving, over = Event(), Event()

        def arrive(worker):
            number = 0
            while not over.is_set():
                number += 1
                arriving.set()
                try:
                    store.add(f"key-{worker}-{number % 10}", entry(ended - SECOND))
                except part("AccessEnded"):
                    pass

        with ThreadPoolExecutor(4) as pool:
            workers = [pool.submit(arrive, worker) for worker in range(4)]
            try:
                assert arriving.wait(PATIENCE)
                store.end_user("ali", ended)
            finally:
                over.set()
            for worker in workers:
                worker.result(PATIENCE)
        assert store.count() == 0
