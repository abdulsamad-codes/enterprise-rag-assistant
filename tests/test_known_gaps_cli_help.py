"""The command line names the roles that can be used. The API never does."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core.config import ROLE_DEPARTMENTS, allowed_departments
from src.ingestion.chunking import Chunk
from tests.hashes import hashed

ROOT = Path(__file__).resolve().parents[1]
# A customer's own access file. None of its roles exists in the demo.
UNIVERSITY = """
departments = ["public", "records"]
excluded_paths = []

[roles]
student = ["public"]
exam-office = ["public", "records"]

[[paths]]
path = "students"
department = "public"

[[paths]]
path = "registry"
department = "records"
"""


def words(text):
    return set(re.findall(r"[\w-]+", text))


def test_ask_help_lists_supported_roles(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["ask", "--help"])

    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    for role in ("new_hire", "hr", "finance", "engineer"):
        assert role in help_text


def test_unknown_role_error_suggests_supported_roles(tmp_path, capsys):
    code = cli.main(["ask", "--role", "admin", "--db", str(tmp_path / "missing.db"), "policy"])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    for role in ("new_hire", "hr", "finance", "engineer"):
        assert role in captured.err


@pytest.mark.parametrize(
    "arguments, code", [(["--help"], 0), (["--role", "hr", "policy"], 2)], ids=["help", "unknown role"]
)
def test_a_customers_own_roles_are_listed_and_not_the_demos(tmp_path, arguments, code):
    access = tmp_path / "access.toml"
    access.write_text(UNIVERSITY, encoding="utf-8")
    # The access file is read once at the start, so this needs a process of its own.
    done = subprocess.run(
        [sys.executable, "-m", "src.cli", "ask", *arguments], cwd=ROOT,
        env={**os.environ, "ACCESS_CONFIG_PATH": str(access), "PYTHONIOENCODING": "utf-8"},
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )

    assert done.returncode == code, done.stderr
    shown = words(done.stdout + done.stderr)
    assert {"student", "exam-office"} <= shown
    # The one that was typed is repeated in the error, so it is no sign of the demo's table.
    assert shown.isdisjoint({"new_hire", "finance", "engineer"})


def test_the_api_never_lists_the_roles(tmp_path, monkeypatch):
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    auth = TokenAuth(
        "test-only-signing-secret-at-least-32-bytes", {"alice": (hashed("test-password"), "hr")}
    )
    app = create_app(
        chunks=[Chunk("company/a.md#000", "company/a.md", "general", "policy")],
        auth=auth,
        client_factory=lambda: None,  # No reply here needs a model.
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        headers = {"Authorization": "Bearer " + auth.issue("alice", "hr")}
        named = client.post("/ask", json={"question": "policy", "role": "admin"}, headers=headers)
        # Cannot happen with a real token. This is what the caller would see if it did.
        monkeypatch.setattr(auth, "identify", lambda _token: ("alice", "admin"))
        unknown = client.post("/ask", json={"question": "policy"}, headers=headers)

    assert (named.status_code, unknown.status_code) == (422, 503)
    for reply in (named, unknown):
        assert words(reply.text).isdisjoint(ROLE_DEPARTMENTS)
    # The service uses this message too, so the list belongs to the command line alone.
    with pytest.raises(ValueError) as refused:
        allowed_departments("admin")
    assert str(refused.value) == "Unknown role: 'admin'"
