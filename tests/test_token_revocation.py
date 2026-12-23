"""A token stops working when its user should no longer be signed in (FR-17)."""

import json
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import AUDIENCE, ISSUER, TokenAuth
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed

SECRET = "test-only-signing-secret-at-least-32-bytes"
CHUNK = "general/a.md#000"


def new_auth(password="test-password", role="new_hire"):
    return TokenAuth(SECRET, {"alice": (hashed(password), role), "bob": (hashed("test-password"), "new_hire")})


def claims_of(token):
    return jwt.decode(token, SECRET, algorithms=["HS256"], audience=AUDIENCE, issuer=ISSUER)


def signed(claims):
    return jwt.encode(claims, SECRET, algorithm="HS256")


@pytest.fixture
def auth():
    return new_auth()


# --- issuer, audience and token ID ---


def test_a_token_names_its_issuer_audience_and_own_id(auth):
    first = claims_of(auth.login("alice", "test-password"))
    second = claims_of(auth.login("alice", "test-password"))

    assert first["iss"] == ISSUER
    assert first["aud"] == AUDIENCE
    assert first["jti"] != second["jti"]


@pytest.mark.parametrize("claim", ["iss", "aud"])
@pytest.mark.parametrize("change", ["wrong", "missing"])
def test_a_wrong_or_missing_issuer_or_audience_is_rejected(auth, claim, change):
    # A live token's own claims, so only the one changed claim can be the reason.
    claims = claims_of(auth.login("alice", "test-password"))
    assert auth.verify(signed(claims)) == "new_hire"
    if change == "wrong":
        claims[claim] = "another-service"
    else:
        del claims[claim]

    with pytest.raises(ValueError):
        auth.verify(signed(claims))


@pytest.mark.parametrize("token_id", [None, "never-issued", 7, ["a"]])
def test_a_token_this_service_did_not_issue_is_rejected(auth, token_id):
    claims = claims_of(auth.login("alice", "test-password"))
    if token_id is None:
        del claims["jti"]
    else:
        claims["jti"] = token_id

    with pytest.raises(ValueError):
        auth.verify(signed(claims))


def test_a_live_token_id_cannot_be_used_for_another_user(auth):
    claims = claims_of(auth.login("alice", "test-password"))
    claims["sub"] = "bob"

    with pytest.raises(ValueError):
        auth.verify(signed(claims))


def test_a_live_token_cannot_be_given_another_role(auth):
    claims = claims_of(auth.login("alice", "test-password"))
    claims["role"] = "hr"

    with pytest.raises(ValueError):
        auth.verify(signed(claims))


def test_a_live_token_without_an_expiry_is_rejected(auth):
    claims = claims_of(auth.login("alice", "test-password"))
    del claims["exp"]

    with pytest.raises(ValueError):
        auth.verify(signed(claims))


def test_an_expired_token_is_rejected_while_still_remembered():
    earlier = datetime.now(timezone.utc) - timedelta(minutes=31)
    auth = TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")}, now=lambda: earlier)
    token = auth.login("alice", "test-password")
    assert auth.live_tokens() == 1

    with pytest.raises(ValueError):
        auth.verify(token)


# --- logout ---


def test_logout_ends_only_that_token(auth):
    laptop = auth.login("alice", "test-password")
    phone = auth.login("alice", "test-password")
    other = auth.login("bob", "test-password")

    assert auth.logout(laptop) == "alice"

    with pytest.raises(ValueError):
        auth.verify(laptop)
    assert auth.verify(phone) == "new_hire"
    assert auth.verify(other) == "new_hire"


def test_an_invalid_token_cannot_log_out(auth):
    token = auth.login("alice", "test-password")
    auth.logout(token)

    for bad in (token, "not-a-token"):
        with pytest.raises(ValueError):
            auth.logout(bad)


def test_two_logouts_at_once_succeed_only_once(auth, monkeypatch):
    token = auth.login("alice", "test-password")
    checked = auth._claims(token)
    # Both requests passed the check before either removed the token.
    monkeypatch.setattr(auth, "_claims", lambda _token: checked)

    assert auth.logout(token) == "alice"
    with pytest.raises(ValueError):
        auth.logout(token)


# --- changed users: settings are read at startup, so a change comes with a restart ---


@pytest.mark.parametrize("change", [{"password": "new-password"}, {"role": "finance"}, {}])
def test_a_restart_ends_every_earlier_token(auth, change):
    token = auth.login("alice", "test-password")

    with pytest.raises(ValueError):
        new_auth(**change).verify(token)


# --- memory ---


def test_expired_tokens_are_forgotten():
    now = [datetime.now(timezone.utc)]
    auth = TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")}, now=lambda: now[0])
    for _ in range(5):
        auth.login("alice", "test-password")
    assert auth.live_tokens() == 5

    now[0] += timedelta(minutes=31)
    auth.login("alice", "test-password")

    assert auth.live_tokens() == 1


# --- over HTTP ---


@pytest.fixture
def path(tmp_path, monkeypatch):
    log = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(log))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    return log


class Provider:
    def generate(self, _prompt):
        return Completion(json.dumps({"answer": "Use the form.", "citations": [CHUNK]}), 4, 2)


@pytest.fixture
def client(path):
    app = create_app(
        chunks=[Chunk(CHUNK, "general/a.md", "general", "holiday form")],
        auth=new_auth(), client_factory=Provider,
    )
    with TestClient(app) as running:
        yield running


def sign_in(client):
    reply = client.post("/auth/login", json={"username": "alice", "password": "test-password"})
    return {"Authorization": f"Bearer {reply.json()['token']}"}


def ask(client, headers):
    return client.post("/ask", json={"question": "holiday"}, headers=headers)


def test_after_logout_the_token_cannot_ask(client):
    headers = sign_in(client)
    assert ask(client, headers).status_code == 200

    reply = client.post("/auth/logout", headers=headers)

    assert reply.status_code == 204
    assert reply.content == b""
    refused = ask(client, headers)
    assert refused.status_code == 401
    # The same words as any other bad token.
    assert refused.json() == {"detail": "invalid or expired token"}


def test_logout_needs_a_valid_token(client):
    headers = sign_in(client)
    client.post("/auth/logout", headers=headers)

    for sent in (None, headers, {"Authorization": "Bearer nonsense"}):
        reply = client.post("/auth/logout", headers=sent)
        assert reply.status_code == 401
        assert reply.json() == {"detail": "invalid or expired token"}


def test_logout_is_recorded(client, path):
    reply = client.post("/auth/logout", headers=sign_in(client))

    event = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert event["event"] == "sign_out"
    assert event["user"] == "alice"
    assert event["request_id"] == reply.headers["X-Request-ID"]


def test_the_token_ends_even_when_logout_cannot_be_recorded(client, monkeypatch):
    headers = sign_in(client)

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("src.core.query_log.QueryLogger.record_sign_out", broken)

    reply = client.post("/auth/logout", headers=headers)

    assert reply.status_code == 503
    assert "disk" not in reply.text
    assert ask(client, headers).status_code == 401
