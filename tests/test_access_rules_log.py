"""The audit log shows which access rules were in use when a question was answered (SEC-CFG-002).

Without this, nobody could find out later whether a person was allowed to read a page at that
time. The rules can change between two starts, and the log looked the same before and after.

In every question's record and not in one record at the start: the log keeps about a week, so a
service that runs for longer would lose that one.
"""

import hashlib
import json
from pathlib import Path

import pytest

from src.core import config
from src.core.query_log import QueryLogger, log_files, verify_log
from tests.test_access_choice import run
from tests.test_access_config import VALID, _rule

OTHER = VALID.replace('worker = ["staff"]', 'worker = ["staff", "payroll"]')

# A service with one page and one person, asked two questions. The first finds the page.
SERVICE = """
import sys
from pathlib import Path
from fastapi.testclient import TestClient
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_reply

page, department, role, new_rules = sys.argv[1:]

class Provider:
    def generate(self, _prompt):
        return Completion(model_reply(page + "#000"), 4, 2)

app = create_app(
    chunks=[Chunk(page + "#000", page, department, "holiday form")],
    auth=TokenAuth("test-only-signing-secret-at-least-32-bytes", {"alice": (hashed("pw"), role)}),
    client_factory=Provider,
)
with TestClient(app) as client:
    if new_rules:
        Path("rules.toml").write_text(new_rules, encoding="utf-8", newline="")
    token = client.post("/auth/login", json={"username": "alice", "password": "pw"}).json()["token"]
    for question in ("holiday", "nothing"):
        reply = client.post(
            "/ask", json={"question": question}, headers={"Authorization": "Bearer " + token}
        )
        assert reply.status_code == 200, reply.text
"""


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def serve(folder, rules=None, new_rules=""):
    """Run the service with these rules, or the demo. Returns what it wrote to its own output."""
    if rules is None:
        setting, person = "demo", ("general/a.md", "general", "new_hire")
    else:
        setting, person = "rules.toml", ("guide/a.md", "staff", "worker")
        (folder / setting).write_text(rules, encoding="utf-8", newline="")
    done = run(
        folder, "-c", SERVICE, *person, new_rules,
        ACCESS_CONFIG_PATH=setting, QUERY_LOG_PATH=str(folder / "log" / "q.jsonl"),
    )
    assert done.returncode == 0, done.stderr
    return done.stderr


def questions(folder):
    """The status and the rules of every question in the log, oldest first."""
    files = log_files(folder / "log" / "q.jsonl")
    assert verify_log(files)[1] is None
    rows = [json.loads(line) for file in files for line in file.read_bytes().splitlines()]
    return [(row["status"], row.get("access_rules")) for row in rows if row["event"] == "question"]


# --- the fingerprint of a customer's file ---


@pytest.mark.parametrize("content", [
    pytest.param(VALID.encode(), id="as written"),
    pytest.param(VALID.replace("\n", "\r\n").encode(), id="Windows line ends"),
    pytest.param(b"\xef\xbb\xbf" + VALID.encode(), id="mark at the start"),
])
def test_the_fingerprint_is_the_one_that_every_tool_shows(tmp_path, content):
    # Of the exact bytes, so an administrator can compare it with Get-FileHash or sha256sum.
    file = tmp_path / "rules.toml"
    file.write_bytes(content)

    assert config.load_access_config(file).sha256 == hashlib.sha256(content).hexdigest()


def test_the_fingerprint_belongs_to_the_rules_that_were_checked(tmp_path, monkeypatch):
    # A file that is saved at this moment must not give the old rules a new fingerprint.
    versions = [VALID.encode(), OTHER.encode()]
    monkeypatch.setattr(
        Path, "read_bytes", lambda _path: versions.pop(0) if len(versions) > 1 else versions[0]
    )

    loaded = config.load_access_config(tmp_path / "rules.toml")

    assert (loaded.roles["worker"], loaded.sha256) == (frozenset({"staff"}), digest(VALID))


# --- the audit log ---


def test_each_question_shows_the_customers_rules(tmp_path):
    serve(tmp_path, VALID)

    assert questions(tmp_path) == [("found", digest(VALID)), ("not_found", digest(VALID))]


def test_each_question_shows_that_the_demo_rules_were_used(tmp_path):
    serve(tmp_path)

    assert questions(tmp_path) == [("found", "demo"), ("not_found", "demo")]


def test_a_file_that_changes_while_the_service_runs_does_not_change_the_log(tmp_path):
    # The service reads the file once, so the old rules still decide who may read what.
    serve(tmp_path, VALID, new_rules=OTHER)

    assert (tmp_path / "rules.toml").read_text(encoding="utf-8") == OTHER
    assert {rules for _status, rules in questions(tmp_path)} == {digest(VALID)}


def test_the_log_shows_from_which_question_on_new_rules_were_used(tmp_path):
    serve(tmp_path, VALID)
    serve(tmp_path, OTHER)

    assert [rules for _status, rules in questions(tmp_path)] == [digest(VALID)] * 2 + [digest(OTHER)] * 2


@pytest.mark.parametrize("status", ["found", "not_found", "limited", "unavailable"])
def test_a_question_shows_the_rules_whatever_its_result(tmp_path, status):
    path = tmp_path / "q.jsonl"
    logger = QueryLogger(path)
    logger.record(role="hr", retrieved=[], citations=[], latency_ms=1.0, status=status)
    logger.close()

    record, = map(json.loads, path.read_bytes().splitlines())
    assert (record["status"], record.get("access_rules")) == (status, "demo")


# --- what the service says when it starts ---


def test_the_service_says_which_file_it_uses(tmp_path):
    rules = VALID + _rule("handbook", "staff")
    said = serve(tmp_path, rules)

    line, = [line for line in said.splitlines() if digest(rules) in line]
    assert "3 roles" in line and "4 path rules" in line
    # The names belong to the customer, and this output is often sent to other systems.
    names = ("zebra", "worker", "accountant", "keeper", "payroll", "money", "handbook", "rules.toml")
    assert not [name for name in names if name in said]


def test_the_service_warns_that_it_uses_the_demo_rules(tmp_path):
    said = serve(tmp_path)

    line, = [line for line in said.splitlines() if "demo access rules" in line]
    assert "not for real documents" in line
