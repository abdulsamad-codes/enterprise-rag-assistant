"""The service is ready before it takes traffic, or it does not start (NFR-15)."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk
from src.retrieval import live_index
from tests.hashes import hashed
from tests.test_oidc import ENVIRONMENT

ROOT = Path(__file__).resolve().parents[1]
SECRET = "test-only-signing-secret-at-least-32-bytes"


def accounts(role="finance", name="alice"):
    return json.dumps({name: {"password_hash": hashed("test-password"), "role": role}})


# A complete, correct installation. Each test breaks one part of it.
WORKING = {
    "API_TOKEN_SECRET": SECRET,
    "API_LOCAL_ACCOUNTS": "1",
    "API_USERS_JSON": accounts(),
    "GROQ_API_KEY": "zebra-key",
}
COMPANY = {**ENVIRONMENT, "OIDC_UI_URL": "https://chat.example.com/"}


class NoAnswer:
    def generate(self, _prompt):
        raise AssertionError("the model must not be called")


def put(path, document_id="finance/a.md", department="finance"):
    store = ChunkStore(str(path))
    try:
        store.replace_document(
            document_id, [Chunk(f"{document_id}#000", document_id, department, "expense form")]
        )
    finally:
        store.close()


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "zebra-folder.db"
    put(path)
    # Old enough that the loaded copy is trusted, so any second build is a real mistake.
    past = time.time() - 3600
    os.utime(path, (past, past))
    return path


@pytest.fixture(autouse=True)
def environment(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith(("OIDC_", "API_", "LIMIT_")) or name == "GROQ_API_KEY":
            monkeypatch.delenv(name)
    for name, value in WORKING.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))


def refusal(app):
    """Start an app that must refuse, and return the error."""
    with pytest.raises(RuntimeError) as caught:
        with TestClient(app):
            pass
    error = caught.value
    # Uvicorn prints the error and what caused it. A driver's message quotes the path, and a
    # JSON error carries the whole setting, so neither may be attached.
    assert error.__cause__ is None and error.__context__ is None
    return str(error)


def test_a_correct_installation_starts(database):
    with TestClient(create_app(db_path=str(database))) as client:
        assert client.get("/health").json() == {"status": "ok"}


def test_the_index_is_built_once_and_before_the_first_request(database, monkeypatch):
    builds = []
    real = live_index.BM25Index

    def build(chunks):
        builds.append(len(chunks))
        return real(chunks)

    monkeypatch.setattr(live_index, "BM25Index", build)

    with TestClient(create_app(db_path=str(database))) as client:
        assert builds == [1]
        for _ in range(3):
            assert client.get("/health").status_code == 200
    assert builds == [1]


def test_a_missing_database_stops_startup_and_is_not_created(tmp_path):
    missing = tmp_path / "zebra-folder.db"

    message = refusal(create_app(db_path=str(missing)))

    assert "CHUNK_DB_PATH" in message and "ingest" in message
    assert "zebra" not in message
    assert not missing.exists()


@pytest.mark.parametrize("state", ["damaged", "empty"])
def test_an_unusable_database_stops_startup(database, state):
    if state == "damaged":
        database.write_bytes(b"this is not a database")
    else:
        store = ChunkStore(str(database))
        store.delete_document("finance/a.md")
        store.close()

    message = refusal(create_app(db_path=str(database)))

    assert "CHUNK_DB_PATH" in message and "ingest" in message
    assert "zebra" not in message


@pytest.mark.parametrize(
    ("changes", "setting"),
    [
        ({"API_TOKEN_SECRET": ""}, "API_TOKEN_SECRET"),
        ({"API_TOKEN_SECRET": "zebra-short"}, "API_TOKEN_SECRET"),
        ({"API_LOCAL_ACCOUNTS": "zebra"}, "API_LOCAL_ACCOUNTS"),
        # Nobody could ever sign in, so the service would be running for nothing.
        ({"API_LOCAL_ACCOUNTS": "0"}, "API_LOCAL_ACCOUNTS"),
        ({"API_USERS_JSON": ""}, "API_USERS_JSON"),
        ({"API_USERS_JSON": '{"zebra": '}, "API_USERS_JSON"),
        ({"API_USERS_JSON": accounts(role="zebra")}, "API_USERS_JSON"),
        ({"API_USERS_JSON": accounts(name="oidc:zebra")}, "API_USERS_JSON"),
        ({"API_USERS_JSON": '{"alice": {"password": "zebra", "role": "hr"}}'}, "API_USERS_JSON"),
        ({"API_USERS_JSON": '{"alice": {"password_hash": "zebra", "role": "hr"}}'}, "API_USERS_JSON"),
        # A working local account must not hide a mistake in company sign-in.
        ({**COMPANY, "OIDC_CLIENT_ID": ""}, "OIDC_CLIENT_ID"),
        ({**COMPANY, "OIDC_UI_URL": "http://zebra.example.com/"}, "OIDC_UI_URL"),
        ({**COMPANY, "OIDC_UI_URL": "http://[zebra]/"}, "OIDC_UI_URL"),
        ({**COMPANY, "OIDC_REDIRECT_URI": "http://[zebra]/"}, "OIDC_REDIRECT_URI"),
        ({**COMPANY, "OIDC_GROUP_ROLES": '[{"group": "g", "role": "zebra"}]'}, "OIDC_GROUP_ROLES"),
        ({"GROQ_API_KEY": ""}, "GROQ_API_KEY"),
    ],
)
def test_a_wrong_setting_stops_startup_and_is_named(database, monkeypatch, changes, setting):
    for name, value in changes.items():
        monkeypatch.setenv(name, value)

    message = refusal(create_app(db_path=str(database)))

    assert setting in message
    assert "zebra" not in message


def test_an_error_from_the_model_library_is_not_quoted(database):
    def broken():
        raise RuntimeError("could not use zebra-key")

    message = refusal(create_app(db_path=str(database), client_factory=broken))

    assert "model client" in message
    assert "zebra" not in message


def test_an_empty_corpus_handed_in_by_the_caller_stops_startup():
    assert "empty" in refusal(create_app(chunks=[], client_factory=NoAnswer))


def test_a_label_that_disagrees_with_the_path_rules_stops_startup(database):
    # Labelled for everyone under older rules. The current rules say finance only.
    put(database, "finance/zebra.md", department="general")

    message = refusal(create_app(db_path=str(database)))

    assert "1 stored document" in message and "ingest" in message
    assert "zebra" not in message


def test_stored_documents_with_no_path_rule_any_more_stop_startup(database):
    put(database, "zebra/a.md", department="general")
    put(database, "finance/readmes/zebra.md", department="finance")

    assert "2 stored documents" in refusal(create_app(db_path=str(database)))


def test_a_corpus_handed_in_by_the_caller_needs_no_database(tmp_path):
    app = create_app(
        chunks=[Chunk("general/a.md#000", "general/a.md", "general", "holiday form")],
        db_path=str(tmp_path / "missing.db"), client_factory=NoAnswer,
        auth=TokenAuth(SECRET, {"alice": (hashed("test-password"), "hr")}),
    )

    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}


def test_the_real_server_exits_and_never_opens_its_port(tmp_path):
    # The tests above stand in for the server. This one checks what an operator would see.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    environment = {**os.environ, "CHUNK_DB_PATH": str(tmp_path / "zebra-folder.db")}
    command = [sys.executable, "-m", "uvicorn", "src.api.app:app", "--port", str(port)]

    try:
        done = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=20)
    except subprocess.TimeoutExpired:
        pytest.fail("the server started without a database")

    assert done.returncode != 0
    assert "CHUNK_DB_PATH" in done.stderr
    assert "zebra-folder" not in done.stderr
    assert "Uvicorn running" not in done.stderr
