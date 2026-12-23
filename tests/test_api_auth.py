"""Token and login contracts for the demo API."""

import json
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from src.api.auth import TokenAuth
from tests.hashes import hashed


SECRET = "test-only-signing-secret-at-least-32-bytes"


@pytest.fixture
def auth():
    return TokenAuth(secret=SECRET, users={"alice": (hashed("test-password"), "finance")})


def test_login_issues_a_token_with_the_server_assigned_role(auth):
    token = auth.login("alice", "test-password")

    assert token
    assert auth.verify(token) == "finance"


@pytest.mark.parametrize("username,password", [("alice", "wrong"), ("unknown", "test-password")])
def test_invalid_credentials_do_not_issue_tokens(auth, username, password):
    assert auth.login(username, password) is None


def test_short_signing_secrets_are_rejected():
    with pytest.raises(ValueError):
        TokenAuth(secret="short", users={"alice": (hashed("test-password"), "finance")})


def test_unknown_roles_are_rejected_at_configuration_time():
    with pytest.raises(ValueError):
        TokenAuth(secret=SECRET, users={"alice": (hashed("test-password"), "admin")})


def test_a_signed_token_cannot_claim_a_different_role(auth):
    token = jwt.encode(
        {"sub": "alice", "role": "hr", "exp": datetime.now(timezone.utc) + timedelta(minutes=1)},
        SECRET,
        algorithm="HS256",
    )

    with pytest.raises(ValueError):
        auth.verify(token)


def test_a_token_without_an_expiry_is_rejected(auth):
    token = jwt.encode({"sub": "alice", "role": "finance"}, SECRET, algorithm="HS256")

    with pytest.raises(ValueError):
        auth.verify(token)



def test_authentication_can_be_configured_from_environment(monkeypatch):
    monkeypatch.setenv("API_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("API_LOCAL_ACCOUNTS", "1")
    monkeypatch.setenv(
        "API_USERS_JSON",
        json.dumps({"alice": {"password_hash": hashed("test-password"), "role": "finance"}}),
    )

    auth = TokenAuth.from_env()
    token = auth.login("alice", "test-password")

    assert token
    assert auth.verify(token) == "finance"


@pytest.mark.parametrize("configuration", [
    "", "[]", '{"alice":{}}', '{"alice":[]}', '{"alice":null}',
    json.dumps({"alice": {"password_hash": hashed("test-password"), "role": "admin"}}),
])
def test_invalid_environment_configuration_fails_closed(monkeypatch, configuration):
    monkeypatch.setenv("API_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("API_LOCAL_ACCOUNTS", "1")
    monkeypatch.setenv("API_USERS_JSON", configuration)

    with pytest.raises(ValueError):
        TokenAuth.from_env()
