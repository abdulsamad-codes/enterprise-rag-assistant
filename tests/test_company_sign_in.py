"""Company sign-in through the API: start, callback and ticket (FR-16). The provider is faked."""

import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from src.api.app import StartupError, create_app
from src.api.auth import TokenAuth
from src.api.limits import MAX_SIGN_INS_AT_ONCE
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.test_oidc import COOKIE_SECRET, ENVIRONMENT, Clock, Provider, new_client

UI = "https://chat.example.com/"
FAILED, UNAVAILABLE = UI + "?error=sign_in_failed", UI + "?error=sign_in_unavailable"
NAMES = (*ENVIRONMENT, "OIDC_UI_URL", "OIDC_GROUPS_CLAIM", "OIDC_USER_CLAIM",
         "API_LOCAL_ACCOUNTS", "API_USERS_JSON", "API_TOKEN_SECRET")


@pytest.fixture(autouse=True)
def log(tmp_path, monkeypatch):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(path))
    return path


def events(log):
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


class NoProvider:
    def generate(self, _prompt):
        raise AssertionError("the model must not be called")


@pytest.fixture
def provider():
    return Provider()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def auth(clock):
    users = {"alice": (hashed("test-password"), "hr")}
    return TokenAuth(COOKIE_SECRET, users, now=clock, company_sign_in=True)


@pytest.fixture
def app(provider, clock, auth):
    return create_app(
        chunks=[Chunk("finance/a.md#000", "finance/a.md", "finance", "expense form")],
        client_factory=NoProvider, auth=auth, oidc=new_client(provider, clock), ui_url=UI,
    )


def browser(app):
    # https, because the cookie is only sent over an encrypted connection.
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


def begin(client, provider):
    """Start a sign-in as the browser does. Returns the state."""
    reply = client.get("/auth/oidc/start")
    assert reply.status_code == 303
    query = parse_qs(urlsplit(reply.headers["Location"]).query)
    provider.nonce = query["nonce"][0]
    return query["state"][0]


def come_back(client, provider, **changes):
    values = {"state": begin(client, provider), "code": "code-1", **changes}
    return client.get("/auth/oidc/callback", params={k: v for k, v in values.items() if v is not None})


def ticket_of(reply):
    assert reply.status_code == 303
    assert reply.headers["Location"].startswith(UI + "?ticket=")
    return parse_qs(urlsplit(reply.headers["Location"]).query)["ticket"][0]


def redeem(client, ticket):
    return client.post("/auth/ticket", json={"ticket": ticket})


# --- a correct sign-in ---


def test_a_company_user_signs_in_and_can_ask(app, provider, log):
    with browser(app) as client:
        reply = redeem(client, ticket_of(come_back(client, provider)))
        assert reply.status_code == 200
        headers = {"Authorization": "Bearer " + reply.json()["token"]}
        assert client.post("/ask", json={"question": "holiday"}, headers=headers).json() == {
            "answer": "not found", "citations": [], "sources": [], "found": False,
        }
        assert client.post("/auth/logout", headers=headers).status_code == 204
        assert client.post("/ask", json={"question": "holiday"}, headers=headers).status_code == 401

    signed_in, asked, signed_out, refused = events(log)
    assert (signed_in["event"], signed_in["status"]) == ("sign_in", "success")
    assert (signed_in["user"], signed_in["method"]) == ("oidc:user-1", "company")
    assert signed_in["request_id"] == reply.headers["X-Request-ID"]
    assert (asked["user"], asked["role"]) == ("oidc:user-1", "finance")
    assert (signed_out["event"], signed_out["user"]) == ("sign_out", "oidc:user-1")
    assert (refused["method"], refused["reason"]) == ("token", "ended_token")


def test_a_company_user_never_becomes_the_local_user_of_the_same_name(app, provider, auth):
    provider.claims = {"sub": "alice"}
    with browser(app) as client:
        token = redeem(client, ticket_of(come_back(client, provider))).json()["token"]
    assert auth.identify(token) == ("oidc:alice", "finance")


def test_a_company_token_ends_after_thirty_minutes(auth, clock):
    clock.now -= timedelta(minutes=31)
    token = auth.issue("user-1", "finance")
    with pytest.raises(ValueError):
        auth.identify(token)


def test_a_company_token_with_another_role_is_refused(auth):
    # Signed with the right secret, so only the remembered role can give it away.
    claims = jwt.decode(auth.issue("user-1", "finance"), options={"verify_signature": False})
    assert auth.verify(jwt.encode(claims, COOKIE_SECRET, algorithm="HS256")) == "finance"
    with pytest.raises(ValueError):
        auth.verify(jwt.encode({**claims, "role": "hr"}, COOKIE_SECRET, algorithm="HS256"))


# --- the cookie and what a browser may keep ---


def test_the_cookie_is_protected(app):
    with browser(app) as client:
        cookie = client.get("/auth/oidc/start").headers["Set-Cookie"].casefold()
    for part in ("httponly", "secure", "samesite=lax", "path=/auth/oidc", "max-age=600"):
        assert part in cookie


def test_the_cookie_is_removed_and_nothing_is_cached(app, provider):
    with browser(app) as client:
        for reply in (come_back(client, provider), come_back(client, provider, state="wrong")):
            assert 'oidc_sign_in=""' in reply.headers["Set-Cookie"]
            assert "max-age=0" in reply.headers["Set-Cookie"].casefold()
            assert reply.headers["Cache-Control"] == "no-store"
            assert reply.headers["Referrer-Policy"] == "no-referrer"
        assert redeem(client, "x").headers["Cache-Control"] == "no-store"


# --- tickets ---


def test_a_ticket_works_once(app, provider):
    with browser(app) as client:
        ticket = ticket_of(come_back(client, provider))
        assert redeem(client, ticket).status_code == 200
        assert redeem(client, ticket).status_code == 401


def test_a_ticket_lasts_one_minute(app, provider, clock):
    with browser(app) as client:
        ticket = ticket_of(come_back(client, provider))
        clock.now += timedelta(seconds=60)
        reply = redeem(client, ticket)
        assert reply.status_code == 401
        assert reply.content == redeem(client, "never-issued").content


def test_unused_tickets_are_forgotten(auth, clock):
    for _ in range(5):
        auth.issue_ticket("user-1", "finance")
    clock.now += timedelta(seconds=60)
    auth.issue_ticket("user-1", "finance")
    assert auth.waiting_tickets() == 1


def test_a_ticket_is_not_a_token(app, provider):
    with browser(app) as client:
        headers = {"Authorization": "Bearer " + ticket_of(come_back(client, provider))}
        assert client.post("/ask", json={"question": "x"}, headers=headers).status_code == 401


def test_a_refused_ticket_is_recorded_without_its_value(app, log):
    with browser(app) as client:
        redeem(client, "private-ticket")
    event, = events(log)
    assert (event["status"], event["reason"], event["user"]) == ("failed", "invalid_ticket", None)
    assert "private-ticket" not in log.read_text(encoding="utf-8")


def test_no_token_is_issued_when_the_sign_in_cannot_be_recorded(app, provider, auth, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("private path")

    with browser(app) as client:
        ticket = ticket_of(come_back(client, provider))
        monkeypatch.setattr("src.core.query_log.QueryLogger.record_sign_in", fail)
        reply = redeem(client, ticket)
    assert (reply.status_code, reply.json()) == (503, {"detail": "service unavailable"})
    assert auth.live_tokens() == 0


# --- refusals look the same to the user, and the log has the reason ---


@pytest.mark.parametrize("claims,changes,reason,user", [
    ({"groups": []}, {}, "no_role", "oidc:user-1"),
    ({"groups": "grp-hr"}, {}, "groups_missing", "oidc:user-1"),
    ({"aud": "another-client"}, {}, "invalid_token", None),
    ({}, {"state": "another-state"}, "invalid_state", None),
    ({}, {"code": None}, "code_missing", None),
    ({}, {"code": None, "error": "access_denied"}, "refused_by_provider", None),
])
def test_a_refusal_is_generic_to_the_user_and_exact_in_the_log(
    app, provider, log, claims, changes, reason, user
):
    provider.claims = claims
    with browser(app) as client:
        assert come_back(client, provider, **changes).headers["Location"] == FAILED
    event, = events(log)
    assert (event["event"], event["status"], event["method"]) == ("sign_in", "failed", "company")
    assert (event["reason"], event["user"]) == (reason, user)


def test_a_callback_from_another_browser_is_refused(app, provider):
    with browser(app) as attacker, browser(app) as victim:
        state = begin(attacker, provider)
        reply = victim.get("/auth/oidc/callback", params={"state": state, "code": "code-1"})
    assert reply.headers["Location"] == FAILED


def test_text_from_the_address_is_never_logged(app, provider, log):
    with browser(app) as client:
        come_back(client, provider, code=None, error="private-text", error_description="private-text")
    assert "private-text" not in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", ["/.well-known/openid-configuration", "/token"])
def test_an_unreachable_provider_is_reported_as_an_outage(app, provider, log, path):
    provider.down = (path,)
    with browser(app) as client:
        if path == "/token":
            reply = come_back(client, provider)
        else:
            reply = client.get("/auth/oidc/start")
    assert reply.headers["Location"] == UNAVAILABLE
    event, = events(log)
    assert (event["status"], event["method"]) == ("unavailable", "company")


def test_each_company_step_needs_a_place_before_it_asks_the_provider(
    request, provider, monkeypatch
):
    monkeypatch.setattr("src.api.limits.MAX_SIGN_INS_AT_ONCE", 0)
    monkeypatch.setenv("LIMIT_SIGN_IN_WAIT_SECONDS", "1")
    # Built only now, because the service reads its settings once.
    with browser(request.getfixturevalue("app")) as client:
        assert client.get("/auth/oidc/start").headers["Location"] == UNAVAILABLE
        assert client.get("/auth/oidc/callback").headers["Location"] == UNAVAILABLE
    assert provider.calls == []
    assert MAX_SIGN_INS_AT_ONCE > 0


# --- configuration: what is switched on ---


LOCAL = {"API_LOCAL_ACCOUNTS": "1",
         "API_USERS_JSON": json.dumps({"alice": {"password_hash": hashed("test-password"), "role": "hr"}})}
COMPANY = {**ENVIRONMENT, "OIDC_UI_URL": UI}


def configured(monkeypatch, *groups, **changes):
    values = {"API_TOKEN_SECRET": COOKIE_SECRET}
    for group in groups:
        values |= group
    for name, value in {**values, **changes}.items():
        monkeypatch.setenv(name, value)
    chunks = [Chunk("general/a.md#000", "general/a.md", "general", "holiday form")]
    # No test may reach a real address.
    def no_network(*_args, **_kwargs):
        raise httpx.ConnectError("no network in tests")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    return browser(create_app(chunks=chunks, client_factory=NoProvider))


def log_in(client, name="alice"):
    return client.post("/auth/login", json={"username": name, "password": "test-password"})


def test_local_accounts_are_off_by_default(monkeypatch):
    with configured(monkeypatch, COMPANY, LOCAL, API_LOCAL_ACCOUNTS="") as client:
        known, unknown = log_in(client), log_in(client, "nobody")
    assert known.status_code == unknown.status_code == 403
    assert known.content == unknown.content


def test_local_accounts_can_be_switched_on(monkeypatch):
    with configured(monkeypatch, LOCAL) as client:
        assert log_in(client).status_code == 200


def test_both_can_be_on(monkeypatch):
    with configured(monkeypatch, LOCAL, COMPANY) as client:
        assert log_in(client).status_code == 200
        assert client.get("/auth/oidc/start").headers["Location"] == UNAVAILABLE


def test_company_sign_in_is_absent_until_it_is_configured(monkeypatch):
    with configured(monkeypatch, LOCAL) as client:
        replies = [client.get("/auth/oidc/start"), client.get("/auth/oidc/callback"), redeem(client, "x")]
    assert [reply.status_code for reply in replies] == [404, 404, 404]


@pytest.mark.parametrize("groups,changes", [
    ((), {}),
    ((LOCAL,), {"API_LOCAL_ACCOUNTS": "yes"}),
    ((LOCAL,), {"API_USERS_JSON": ""}),
    # With company sign-in on, these must not quietly count as "no local accounts".
    ((LOCAL, COMPANY), {"API_LOCAL_ACCOUNTS": "yes"}),
    ((LOCAL, COMPANY), {"API_USERS_JSON": "{}"}),
    ((LOCAL,), {"API_USERS_JSON": LOCAL["API_USERS_JSON"].replace("alice", "oidc:alice")}),
    ((LOCAL, COMPANY), {"OIDC_CLIENT_ID": ""}),
    ((LOCAL, COMPANY), {"OIDC_UI_URL": ""}),
    ((LOCAL, COMPANY), {"OIDC_UI_URL": "http://chat.example.com/"}),
    ((LOCAL, COMPANY), {"OIDC_UI_URL": "https://chat.example.com/?a=b"}),
    ((COMPANY,), {"API_TOKEN_SECRET": "short"}),
])
def test_a_wrong_configuration_lets_nobody_in(monkeypatch, groups, changes):
    client = configured(monkeypatch, *groups, **changes)
    with pytest.raises(StartupError):
        with client:
            pass
    # Without the startup check, which only runs inside "with", every way in is still shut.
    replies = [log_in(client), client.get("/auth/oidc/start"), redeem(client, "x")]
    assert [reply.status_code for reply in replies] == [503, 503, 503]
