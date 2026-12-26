"""What the parts of the API must keep between requests, and give back at shutdown."""

import json
import os

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.ingestion.chunking import Chunk
from tests.hashes import hashed

PAGE = Chunk("general/leave.md#000", "general/leave.md", "general", "Ask for leave early.")


class NoAnswer:
    """The questions here match no page, so the model is never needed."""


@pytest.fixture
def configured(monkeypatch, tmp_path):
    """Settings from the environment, as in a real installation."""
    for name in [name for name in os.environ if name.startswith("OIDC_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("API_TOKEN_SECRET", "test-only-signing-secret-at-least-32-bytes")
    monkeypatch.setenv("API_LOCAL_ACCOUNTS", "1")
    users = {"alice": {"password_hash": hashed("correct horse"), "role": "new_hire"}}
    monkeypatch.setenv("API_USERS_JSON", json.dumps(users))
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))


def test_a_token_from_one_request_is_accepted_by_the_next(configured):
    # The accepted tokens live with the sign-in settings, so reading those again loses them.
    with TestClient(create_app(chunks=[PAGE], client_factory=NoAnswer)) as client:
        signed_in = client.post(
            "/auth/login", json={"username": "alice", "password": "correct horse"}
        )
        assert signed_in.status_code == 200

        reply = client.post(
            "/ask", json={"question": "zebra"},
            headers={"Authorization": f"Bearer {signed_in.json()['token']}"},
        )

    assert (reply.status_code, reply.json()["found"]) == (200, False)


def test_the_log_is_closed_once_when_the_service_stops(configured, monkeypatch):
    closed = []

    class Log:
        def __init__(self, **_settings):
            pass

        def record_sign_in(self, **_event):
            pass

        def wait_until_stored(self):
            pass

        def close(self):
            closed.append(True)

    monkeypatch.setattr("src.api.app.QueryLogger", Log)
    with TestClient(create_app(chunks=[PAGE], client_factory=NoAnswer)) as client:
        client.post("/auth/login", json={"username": "alice", "password": "wrong"})
        assert closed == []

    assert closed == [True]
