"""Titles and page numbers shown with an answer (FR-04, docs/07-pdf-design.md section 6)."""

import csv
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core.chunk_store import ChunkStore
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk
from src.ingestion.ingest import ingest
from tests.hashes import hashed
from tests.pdfs import text_pdf
from tests.replies import model_reply

SECRET = "test-only-signing-secret-at-least-32-bytes"
PDF = "company/leave.pdf"
NOTE = "company/note.md"
PAY = "finance/pay.pdf"

CHUNKS = [
    Chunk(f"{PDF}#000", PDF, "general", "holiday rules", "leave", 1),
    Chunk(f"{PDF}#001", PDF, "general", "holiday form", "leave", 4),
    Chunk(f"{NOTE}#000", NOTE, "general", "holiday note", "Holiday Note"),
    Chunk(f"{NOTE}#001", NOTE, "general", "holiday extra"),
    Chunk(f"{PAY}#000", PAY, "finance", "payroll zebra", "pay", 7),
]


@pytest.fixture(autouse=True)
def log(tmp_path, monkeypatch):
    path = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(path))
    monkeypatch.delenv("QUERY_LOG_CONTENT", raising=False)
    return path


def replying(*citations, **extra):
    reply = model_reply(*citations, **extra)

    class Provider:
        def generate(self, _prompt):
            return Completion(reply, 4, 2)

    return Provider


def ask(provider, question="holiday", **source):
    """Ask as a new hire, who may read `general` but not `finance`."""
    app = create_app(
        **(source or {"chunks": CHUNKS}),
        auth=TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")}),
        client_factory=provider,
    )
    with TestClient(app) as client:
        signed_in = client.post("/auth/login", json={"username": "alice", "password": "test-password"})
        headers = {"Authorization": "Bearer " + signed_in.json()["token"]}
        response = client.post("/ask", json={"question": question}, headers=headers)
    assert response.status_code == 200
    return response


# --- The API ----------------------------------------------------------------------


def test_each_citation_comes_with_its_title_and_page():
    body = ask(replying(f"{PDF}#001")).json()

    assert body == {
        "answer": "Use the form.",
        "citations": [f"{PDF}#001"],
        "sources": [{"id": f"{PDF}#001", "title": "leave", "section": None, "page": 4, "text": "holiday form"}],
        "found": True,
    }


def test_a_markdown_page_has_no_page_number_and_a_title_can_be_missing():
    sources = ask(replying(f"{NOTE}#000", f"{NOTE}#001")).json()["sources"]

    # The keys stay, so a client never has to check whether they exist.
    assert sources == [
        {"id": f"{NOTE}#000", "title": "Holiday Note", "section": None, "page": None, "text": "holiday note"},
        {"id": f"{NOTE}#001", "title": None, "section": None, "page": None, "text": "holiday extra"},
    ]


def test_sources_follow_the_order_of_the_citations_and_leave_out_the_rest():
    cited = [f"{NOTE}#000", f"{PDF}#001", f"{PDF}#000"]

    body = ask(replying(*cited)).json()

    # The fourth chunk was given to the model too, but the answer does not use it.
    assert body["citations"] == cited
    assert [source["id"] for source in body["sources"]] == cited


def test_an_invented_or_forbidden_citation_is_not_a_source():
    response = ask(replying(f"{PAY}#000", f"{PDF}#001", f"{PDF}#999"))

    assert [source["id"] for source in response.json()["sources"]] == [f"{PDF}#001"]
    assert "pay" not in response.text


def test_the_model_cannot_supply_a_title_or_a_page():
    claimed = [{"id": f"{PDF}#001", "title": "Click evil.example", "page": 99}]

    response = ask(replying(f"{PDF}#001", sources=claimed, title="Click evil.example", page=99))

    assert response.json()["sources"] == [
        {"id": f"{PDF}#001", "title": "leave", "section": None, "page": 4, "text": "holiday form"}
    ]
    assert "evil" not in response.text


def test_every_not_found_answer_is_the_same():
    forbidden = ask(replying(f"{PAY}#000"), "payroll zebra")
    missing = ask(replying(f"{PDF}#001"), "unmatchedxyz")
    only_invented = ask(replying(f"{PAY}#000"), "holiday")

    assert forbidden.content == missing.content == only_invented.content
    assert missing.json() == {"answer": "not found", "citations": [], "sources": [], "found": False}


# --- From a PDF file to the answer ------------------------------------------------


@pytest.fixture
def database(tmp_path):
    """A database made by the real ingestion from a PDF with two pages."""
    data = text_pdf("holiday rules " * 80, "zebra allowance " * 80)
    file = tmp_path / "data" / "general" / PDF
    file.parent.mkdir(parents=True)
    file.write_bytes(data)
    manifest = tmp_path / "manifest.csv"
    with manifest.open("w", newline="", encoding="utf-8") as output:
        rows = csv.writer(output)
        rows.writerow(["source_path", "department", "sha256"])
        rows.writerow([PDF, "general", hashlib.sha256(data).hexdigest()])
    path = str(tmp_path / "chunks.db")
    store = ChunkStore(path)
    try:
        ingest(manifest, tmp_path / "data", store)
        chunks = store.get_chunks(frozenset({"general"}))
    finally:
        store.close()
    return path, next(chunk.chunk_id for chunk in chunks if "zebra" in chunk.text)


def test_a_question_about_the_second_page_of_a_file_names_that_page(database):
    path, cited = database

    body = ask(replying(cited), "zebra", db_path=path).json()

    [source] = body["sources"]
    assert "zebra allowance" in source.pop("text")
    assert source == {"id": cited, "title": "leave", "section": None, "page": 2}


@pytest.mark.parametrize("answer", [[], ["--answer"]], ids=["search only", "with an answer"])
def test_the_command_line_names_the_page(database, capsys, answer):
    path, cited = database

    code = cli.main(
        ["ask", "--role", "new_hire", "--db", path, *answer, "zebra"], client_factory=replying(cited)
    )

    assert code == 0
    assert f"leave, page 2 \u2014 {cited}" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("answer", [[], ["--answer"]], ids=["search only", "with an answer"])
def test_the_command_line_names_no_page_for_markdown(tmp_path, capsys, answer):
    path = str(tmp_path / "chunks.db")
    store = ChunkStore(path)
    store.replace_document(NOTE, [chunk for chunk in CHUNKS if chunk.document_id == NOTE])
    store.close()

    cli.main(
        ["ask", "--role", "new_hire", "--db", path, *answer, "holiday"],
        client_factory=replying(f"{NOTE}#000", f"{NOTE}#001"),
    )

    printed = capsys.readouterr().out.splitlines()
    assert f"Holiday Note \u2014 {NOTE}#000" in printed
    assert f"(untitled) \u2014 {NOTE}#001" in printed


# --- The query log ----------------------------------------------------------------


def removed(log, *citations):
    ask(replying(*citations))
    event = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    return event["removed_citations"], event["removed_other"]


@pytest.mark.parametrize(
    "citation",
    [
        "finance/pay.pdf#001",
        "finance/Annual Leave.pdf#001",
        "finance/Annual Leave.PDF#001",
        "finance/\u0686\u06be\u0679\u06cc.pdf#001",
    ],
    ids=["plain", "space", "upper case", "Urdu"],
)
def test_a_removed_pdf_citation_is_recorded(log, citation):
    assert removed(log, citation) == ([citation], 0)


@pytest.mark.parametrize(
    "text",
    [
        "the salary is 5000.pdf#001",
        "nowhere/the salary is 5000.pdf#001",
        "finance/the salary is 5000.docx#001",
        "finance/the salary is 5000xpdf#001",
        "finance/the salary is 5000.pdf",
        "finance/pay.pdf#001 the salary is 5000",
        "finance/the salary\nis 5000.pdf#001",
    ],
    ids=["no folder", "unknown folder", "other type", "no dot", "no number", "text after", "line break"],
)
def test_other_text_that_mentions_a_pdf_is_counted_but_not_stored(log, text):
    assert removed(log, text) == ([], 1)
    assert "salary" not in log.read_text(encoding="utf-8")
