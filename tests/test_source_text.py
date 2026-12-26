"""Every source comes with the passage it stands for, so a person can check the answer (FR-22).

A passage may be shown only because the search found it for this role and the answer cites it.
"""

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.auth import TokenAuth
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.replies import model_reply

FEES = "company/fees.md"
PAY = "finance/pay.md"
TABLE = "| Fee | Due |\n| --- | --- |\n| Hostel | 15 March |"
URDU = "فیس ۱۵ مارچ تک جمع کروائیں۔\n\nدیر سے جمع کروانے پر جرمانہ ہو\u200cگا۔"

CHUNKS = [
    Chunk(f"{FEES}#000", FEES, "general", "holiday fees are due by 15 March", "Fees"),
    Chunk(f"{FEES}#001", FEES, "general", f"holiday table\n\n{TABLE}", "Fees"),
    Chunk(f"{FEES}#002", FEES, "general", "holiday uncited walrus", "Fees"),
    Chunk(f"{PAY}#000", PAY, "finance", "holiday payroll zebra", "Pay"),
]


@pytest.fixture(autouse=True)
def log(tmp_path, monkeypatch):
    path = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(path))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    return path


def ask(*citations, chunks=CHUNKS, role="new_hire", **extra):
    """Ask about holidays, with a model that cites these chunks whatever it was given."""

    class Provider:
        def generate(self, _prompt):
            return Completion(model_reply(*citations, **extra), 4, 2)

    app = create_app(
        chunks=chunks,
        auth=TokenAuth("test-only-signing-secret-at-least-32-bytes",
                       {"alice": (hashed("test-password"), role)}),
        client_factory=Provider,
    )
    with TestClient(app) as client:
        token = client.post(
            "/auth/login", json={"username": "alice", "password": "test-password"}
        ).json()["token"]
        reply = client.post(
            "/ask", json={"question": "holiday"}, headers={"Authorization": f"Bearer {token}"}
        )
    assert reply.status_code == 200
    return reply


def shown(text):
    """How this passage arrives."""
    chunk = Chunk(f"{FEES}#000", FEES, "general", text, "Fees")
    [source] = ask(chunk.chunk_id, chunks=[chunk]).json()["sources"]
    return source["text"]


# --- The right passage ----------------------------------------------------------------------


def test_each_source_has_its_own_passage_in_the_order_of_the_citations():
    sources = ask(f"{FEES}#001", f"{FEES}#000").json()["sources"]

    assert [(source["id"], source["text"]) for source in sources] == [
        (f"{FEES}#001", f"holiday table\n\n{TABLE}"),
        (f"{FEES}#000", "holiday fees are due by 15 March"),
    ]


@pytest.mark.parametrize("text", [f"holiday\n\n{URDU}", f"holiday\n\n{TABLE}", "holiday\n- one\n\t- two"])
def test_the_passage_arrives_unchanged(text):
    # Urdu needs its joining marks, and a table its lines.
    assert shown(text) == text


def test_a_long_passage_arrives_whole():
    # The part that proves the answer may stand at the end.
    text = "holiday " + "word " * 1500 + "the end"
    assert shown(text) == text


def test_the_model_cannot_supply_or_change_a_passage():
    claimed = [{"id": f"{FEES}#000", "text": "evil"}]

    reply = ask(f"{FEES}#000", sources=claimed, text="evil")

    assert reply.json()["sources"][0]["text"] == "holiday fees are due by 15 March"
    assert "evil" not in reply.text


# --- Nobody sees more than before -----------------------------------------------------------


def test_a_passage_that_the_answer_does_not_cite_is_not_sent():
    # The model got it, but the person must not read through whatever the search found.
    assert "walrus" not in ask(f"{FEES}#000").text


def test_a_passage_of_another_department_is_never_sent():
    reply = ask(f"{PAY}#000", f"{FEES}#000")

    assert [source["id"] for source in reply.json()["sources"]] == [f"{FEES}#000"]
    assert "zebra" not in reply.text


def test_the_same_passage_is_sent_to_somebody_who_may_read_it():
    # Without this, the test above would also pass if nobody ever got the passage.
    assert "zebra" in ask(f"{PAY}#000", role="finance").text


@pytest.mark.parametrize("cited", [f"{PAY}#000", f"{FEES}#999"])
def test_not_found_holds_no_passage(cited):
    assert ask(cited).json() == {"answer": "not found", "citations": [], "sources": [], "found": False}


def test_the_audit_log_does_not_get_the_passage(log):
    ask(f"{FEES}#000")

    text = log.read_text(encoding="utf-8")
    assert f"{FEES}#000" in text
    assert "15 March" not in text


# --- Safe to show ---------------------------------------------------------------------------


@pytest.mark.parametrize("hostile, harmless", [
    ("![x](https://evil.example/?q=1)", "![x] (https://evil.example/?q=1)"),
    ("[click](https://evil.example)", "[click] (https://evil.example)"),
    ("<img src=x onerror=alert(1)>", "< img src=x onerror=alert(1)>"),
    ("a\x1b[31mred\x07", "a[31mred"),
    ("in\u200bvis\u202eible", "invisible"),
])
def test_a_passage_is_made_as_safe_as_the_answer(hostile, harmless):
    # Our page shows plain text anyway. Another program that uses the API may not.
    assert shown(f"holiday {hostile}") == f"holiday {harmless}"
