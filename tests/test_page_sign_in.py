"""Signing in on the chat page, in a way that survives a reload (docs/11-chat-page-design.md).

The service puts the token into a cookie that no script can read. Another website must not be
able to use that cookie, and programs that send the token themselves must notice no change.
"""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.test_oidc import COOKIE_SECRET, Clock, Provider, new_client

COOKIE = "__Host-thalven"
PAGE = {"X-Thalven-Page": "1"}
CHUNK = "people/leave.md#000"
QUESTION = {"question": "zebra leave"}
PASSWORD = {"username": "alice", "password": "test-password"}
EXPIRED = {"detail": "invalid or expired token"}


class Model:
    def generate(self, _prompt):
        return Completion(json.dumps({"answered": True, "answer": "Ask.", "citations": [CHUNK]}), 1, 1)


@pytest.fixture(autouse=True)
def log(tmp_path, monkeypatch):
    path = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(path))
    return path


@pytest.fixture
def clock():
    return Clock()


def _app(clock, users=True, company=True):
    accounts = {"alice": (hashed("test-password"), "hr")} if users else {}
    return create_app(
        chunks=[Chunk(CHUNK, "people/leave.md", "people", "zebra leave form")],
        client_factory=Model,
        auth=TokenAuth(COOKIE_SECRET, accounts, now=clock, company_sign_in=company),
        oidc=new_client(Provider(), clock) if company else None,
        ui_url="https://chat.example.com/" if company else None,
    )


@pytest.fixture
def app(clock):
    return _app(clock)


def _browser(app, headers=PAGE):
    # https, because the cookie is only sent over an encrypted connection.
    return TestClient(app, base_url="https://testserver", headers=headers, follow_redirects=False)


def _signed_in(app):
    page = _browser(app)
    assert page.post("/auth/login", json=PASSWORD).status_code == 200
    assert page.cookies.get(COOKIE)
    return page


def _with_cookie(app, value, headers=None):
    """A fresh browser window that has only the cookie, as after a reload."""
    client = _browser(app, headers or {})
    client.cookies.set(COOKIE, value, domain="testserver.local", path="/")
    return client


# --- Signing in sets the cookie, and the page never sees the token ---


def test_the_page_gets_a_cookie_and_not_the_token(app):
    page = _browser(app)
    reply = page.post("/auth/login", json=PASSWORD)

    assert reply.status_code == 200
    assert reply.json() == {
        "user": "alice", "role": "hr", "company": False, "expires": reply.json()["expires"]}
    assert page.cookies.get(COOKIE) not in (None, "")
    assert page.cookies.get(COOKIE) not in reply.text
    assert reply.headers["Cache-Control"] == "no-store"


def test_the_cookie_is_protected(app):
    cookie = _browser(app).post("/auth/login", json=PASSWORD).headers["Set-Cookie"]
    parts = {part.strip().lower() for part in cookie.split(";")[1:]}

    # The name starts with __Host-, so browsers refuse it with a Domain or another path.
    assert cookie.startswith(COOKIE + "=")
    assert {"httponly", "secure", "samesite=strict", "path=/", "max-age=1800"} <= parts
    assert not any(part.startswith("domain") for part in parts)


def test_a_company_ticket_gives_the_page_a_cookie_too(app, clock):
    auth = TokenAuth(COOKIE_SECRET, {}, now=clock, company_sign_in=True)
    company = create_app(
        chunks=[Chunk(CHUNK, "people/leave.md", "people", "zebra leave form")],
        client_factory=Model, auth=auth, oidc=new_client(Provider(), clock),
        ui_url="https://chat.example.com/",
    )
    page = _browser(company)
    reply = page.post("/auth/ticket", json={"ticket": auth.issue_ticket("alice", "hr")})

    assert reply.status_code == 200
    # Without the "oidc:" that we put before the name ourselves.
    assert reply.json() == {
        "user": "alice", "role": "hr", "company": True, "expires": reply.json()["expires"]}
    assert page.cookies.get(COOKIE) not in reply.text
    assert page.post("/ask", json=QUESTION).json()["found"] is True


@pytest.mark.parametrize("body", [
    {"username": "alice", "password": "wrong"}, {"username": "nobody", "password": "wrong"}])
def test_a_failed_sign_in_sets_no_cookie(app, body):
    reply = _browser(app).post("/auth/login", json=body)

    assert reply.status_code == 401
    assert "Set-Cookie" not in reply.headers


def test_no_cookie_is_given_when_the_sign_in_cannot_be_recorded(app, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("The disk is full")

    monkeypatch.setattr("src.core.query_log.QueryLogger.record_sign_in", broken)
    reply = _browser(app).post("/auth/login", json=PASSWORD)

    assert reply.status_code == 503
    assert "Set-Cookie" not in reply.headers


# --- After a reload ---


def test_a_reload_keeps_the_person_signed_in(app, clock):
    cookie = _signed_in(app).cookies.get(COOKIE)
    clock.now += timedelta(minutes=29)

    reloaded = _with_cookie(app, cookie, PAGE)
    me = reloaded.get("/auth/me")

    assert me.status_code == 200
    assert (me.json()["user"], me.json()["role"]) == ("alice", "hr")
    assert me.headers["Cache-Control"] == "no-store"
    assert cookie not in me.text
    assert reloaded.post("/ask", json=QUESTION).json()["found"] is True


def test_the_page_is_told_when_the_sign_in_ends(app, clock):
    started = clock.now
    page = _signed_in(app)
    clock.now += timedelta(minutes=10)

    # The same end after a reload: asking who I am does not make it longer.
    expected = (started + timedelta(minutes=30)).replace(microsecond=0)
    assert page.get("/auth/me").json()["expires"] == expected.isoformat()


def test_the_cookie_ends_with_the_token(app, clock):
    cookie = _signed_in(app).cookies.get(COOKIE)
    clock.now += timedelta(minutes=30, seconds=1)

    for reply in (_with_cookie(app, cookie, PAGE).get("/auth/me"),
                  _with_cookie(app, cookie, PAGE).post("/ask", json=QUESTION)):
        assert (reply.status_code, reply.json()) == (401, EXPIRED)


def test_signing_out_ends_the_token_and_removes_the_cookie(app):
    page = _signed_in(app)
    cookie = page.cookies.get(COOKIE)
    reply = page.post("/auth/logout")

    assert reply.status_code == 204
    assert page.cookies.get(COOKIE) is None
    removal = reply.headers["Set-Cookie"].lower()
    # A browser ignores the removal of a __Host- cookie without these two.
    assert "max-age=0" in removal and "secure" in removal and "path=/" in removal
    # A copy of the cookie is worthless too.
    assert _with_cookie(app, cookie, PAGE).get("/auth/me").status_code == 401


# --- Another website cannot use the cookie ---


@pytest.mark.parametrize("headers", [{}, {"X-Thalven-Page": "0"}, {"X-Thalven-Page": ""},
                                     {"X-Thalven-Page": "true"}])
@pytest.mark.parametrize("method,path,body", [
    ("POST", "/ask", QUESTION), ("GET", "/auth/me", None), ("POST", "/auth/logout", None)])
def test_the_cookie_alone_is_not_enough(app, headers, method, path, body):
    cookie = _signed_in(app).cookies.get(COOKIE)

    reply = _with_cookie(app, cookie, headers).request(method, path, json=body)

    assert (reply.status_code, reply.json()) == (401, EXPIRED)
    # And nobody was signed out by it.
    assert _with_cookie(app, cookie, PAGE).get("/auth/me").status_code == 200


def test_no_other_website_gets_permission_to_send_the_header(app):
    reply = _browser(app, {}).options("/ask", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-thalven-page"})

    assert not any(name.lower().startswith("access-control-") for name in reply.headers)


# --- Programs that send the token themselves ---


@pytest.mark.parametrize("headers", [{}, {"X-Thalven-Page": "0"}, {"X-Thalven-Page": "yes"}])
def test_a_program_still_gets_its_token_and_no_cookie(app, headers):
    program = _browser(app, headers)
    reply = program.post("/auth/login", json=PASSWORD)

    assert list(reply.json()) == ["token"]
    assert "Set-Cookie" not in reply.headers
    own = {"Authorization": f"Bearer {reply.json()['token']}"}
    assert program.post("/ask", json=QUESTION, headers=own).json()["found"] is True
    assert program.get("/auth/me", headers=own).json()["user"] == "alice"


@pytest.mark.parametrize("sent", ["Bearer wrong", "Bearer ", "Bearer", "Basic YTpi", "wrong", ""])
def test_a_wrong_token_never_falls_back_to_the_cookie(app, sent):
    page = _signed_in(app)

    for reply in (page.get("/auth/me", headers={"Authorization": sent}),
                  page.post("/ask", json=QUESTION, headers={"Authorization": sent}),
                  page.post("/auth/logout", headers={"Authorization": sent})):
        assert (reply.status_code, reply.json()) == (401, EXPIRED)
    assert page.get("/auth/me").status_code == 200


# --- What the sign-in screen must show ---


@pytest.mark.parametrize("users,company", [(True, True), (True, False), (False, True)])
def test_the_page_learns_which_ways_to_sign_in_exist(clock, users, company):
    reply = _browser(_app(clock, users, company), {}).get("/auth/ways")

    assert reply.status_code == 200
    # Nothing else: no name, no provider and no address.
    assert reply.json() == {"password": users, "company": company}
