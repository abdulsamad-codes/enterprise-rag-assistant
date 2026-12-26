"""The section a Markdown citation points to (FR-04): found, stored and shown."""

import csv
import hashlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.generation.answer import Completion
from src.ingestion.chunking import Chunk, chunk_document, chunk_pdf
from src.ingestion.ingest import ingest
from tests.hashes import hashed
from tests.replies import model_reply
from tests.test_startup import environment, refusal  # noqa: F401 (environment is a fixture)

PAGE = "company/leave.md"
LONG = "word " * 30
SHORT = "word " * 5


def sections(text, **options):
    return [chunk.section for chunk in chunk_document(PAGE, "general", text, **options)]


# --- Which section a chunk belongs to ---------------------------------------------


def test_each_chunk_names_the_section_it_comes_from():
    assert sections(f"# Leave\n\n{LONG}\n\n### Requesting leave\n\n{LONG}") == ["Leave", "Requesting leave"]


def test_every_piece_of_a_long_section_names_it():
    # Only the first piece holds the heading itself.
    text = "## Rules\n\n" + "\n\n".join([LONG] * 6) + f"\n\n## Forms\n\n{LONG}"

    assert sections(text, max_words=70) == ["Rules", "Rules", "Rules", "Forms"]


@pytest.mark.parametrize("start", ["", "---\ntitle: Leave\n---\n\n"], ids=["plain", "front matter"])
def test_text_before_the_first_heading_has_no_section(start):
    assert sections(f"{start}{LONG}\n\n## Rules\n\n{LONG}") == [None, "Rules"]
    # Most of this chunk is above the heading, so its name would mislead.
    assert sections(f"{start}{LONG}\n\n## See also\n\n{SHORT}") == [None]


@pytest.mark.parametrize(
    "text",
    [
        f"# Leave\n\n## Rules\n\n{LONG}",
        f"{SHORT}\n\n## Rules\n\n{LONG}",
        f"## Rules\n\n{LONG}\n\n## See also\n\n{SHORT}",
        f"# Leave\n\n## Contents\n\n{SHORT}\n\n## Rules\n\n{LONG}",
    ],
    ids=["heading alone", "short introduction", "short ending", "several short parts"],
)
def test_a_chunk_made_of_several_sections_names_the_one_with_most_of_its_words(text):
    assert sections(text) == ["Rules"]


def test_the_first_of_two_equal_sections_is_named():
    assert sections(f"## One\n\n{SHORT}\n\n## Two\n\n{SHORT}") == ["One"]


def test_a_comment_in_a_code_example_is_not_a_section():
    assert sections(f"## Setup\n\n```\n# install it\n{LONG}\n```") == ["Setup"]


@pytest.mark.parametrize(
    ("heading", "name"),
    [
        ("## Links and resources {#links}", "Links and resources"),
        ("## Finance{#finance}", "Finance"),
        ('## <i class="fas fa-receipt"></i> Accounts Payable', "Accounts Payable"),
        ("## Runbook for `about.example.com`", "Runbook for about.example.com"),
        ("## **Important** dates", "Important dates"),
        ("## See [the policy](https://example.com/a) first", "See the policy first"),
        ("## Closed ##", "Closed"),
        ("##   Wide   spaces\t", "Wide spaces"),
        ("## Group Channels (g_)", "Group Channels (g_)"),
        ("## Using C# at work", "Using C# at work"),
        ("## \u0686\u06be\u0679\u06cc \u06a9\u06cc \u062f\u0631\u062e\u0648\u0627\u0633\u062a", "\u0686\u06be\u0679\u06cc \u06a9\u06cc \u062f\u0631\u062e\u0648\u0627\u0633\u062a"),
        ("## \u4f11\u5047\u653f\u7b56", "\u4f11\u5047\u653f\u7b56"),
        ("## ", None),
        ("## {#only-an-anchor}", None),
    ],
)
def test_a_section_name_is_what_a_reader_sees_on_the_page(heading, name):
    assert sections(f"{heading}\n\n{LONG}") == [name]


def test_a_huge_heading_gives_a_short_name():
    # The name is repeated with every source, so one line must not fill the reply.
    first, *_ = sections("## " + "holiday " * 900 + f"\n\n{LONG}")

    assert len(first) <= 200
    assert first.startswith("holiday holiday")


def test_the_page_text_and_the_chunk_ids_stay_the_same():
    text = f"## Links {{#links}}\n\n{LONG}\n\n## **Rules**\n\n{LONG}"

    chunks = chunk_document(PAGE, "general", text)

    # Search and the model still get the page exactly as written.
    assert [chunk.text for chunk in chunks] == [f"## Links {{#links}}\n\n{LONG}\n", f"## **Rules**\n\n{LONG}"]
    assert [chunk.chunk_id for chunk in chunks] == [f"{PAGE}#000", f"{PAGE}#001"]


def test_a_pdf_has_pages_and_no_sections():
    chunks = chunk_pdf("company/leave.pdf", "general", [f"# 4 days\n{LONG}"])

    assert [(chunk.page, chunk.section) for chunk in chunks] == [(1, None)]


# --- The database -----------------------------------------------------------------

CITED = f"{PAGE}#000"
PDF = Chunk("company/leave.pdf#000", "company/leave.pdf", "general", "holiday form", "leave", 4)


def rules():
    return Chunk(CITED, PAGE, "general", "holiday rules", "Leave", section="Rules")


def test_the_section_is_stored_and_read_back(tmp_path):
    path = str(tmp_path / "chunks.db")
    store = ChunkStore(path)
    store.replace_document(PAGE, [rules()])
    store.replace_document(PDF.document_id, [PDF])
    store.close()

    reader = ChunkStore(path, must_exist=True)
    try:
        assert reader.get_chunks(KNOWN_DEPARTMENTS) == [rules(), PDF]
    finally:
        reader.close()


TEXT = f"---\ntitle: Leave\n---\n\n## Rules\n\n{LONG}\n"
CHECKSUM = hashlib.sha256(TEXT.encode()).hexdigest()


@pytest.fixture
def old_database(tmp_path):
    """A database from before section names, with one Markdown page and one PDF page."""
    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        f"""
        CREATE TABLE chunks (
            chunk_id TEXT PRIMARY KEY, document_id TEXT NOT NULL,
            department TEXT NOT NULL, text TEXT NOT NULL, title TEXT, page INTEGER
        );
        CREATE TABLE documents (
            document_id TEXT PRIMARY KEY, checksum TEXT NOT NULL, department TEXT NOT NULL
        );
        INSERT INTO chunks VALUES ('{PAGE}#000', '{PAGE}', 'general', 'holiday rules', 'Leave', NULL);
        INSERT INTO chunks VALUES
            ('company/leave.pdf#000', 'company/leave.pdf', 'general', 'holiday form', 'leave', 4);
        INSERT INTO documents VALUES ('{PAGE}', '3:{CHECKSUM}', 'general');
        """
    )
    connection.close()
    return path


def test_opening_an_old_database_for_writing_keeps_everything(old_database):
    # Twice, because the second run finds the column already there.
    for _ in range(2):
        store = ChunkStore(str(old_database))
        try:
            kept = store.get_chunks(KNOWN_DEPARTMENTS)
            assert [(chunk.text, chunk.title, chunk.page, chunk.section) for chunk in kept] == [
                ("holiday rules", "Leave", None, None),
                ("holiday form", "leave", 4, None),
            ]
            assert store.get_document_state(PAGE) == (f"3:{CHECKSUM}", "general")
        finally:
            store.close()


def test_the_service_refuses_an_old_database_and_leaves_it_alone(old_database, environment):  # noqa: F811
    before = old_database.read_bytes()

    message = refusal(create_app(db_path=str(old_database)))

    assert "ingest" in message
    assert old_database.read_bytes() == before


def test_the_next_ingest_gives_unchanged_pages_their_sections(old_database, tmp_path):
    # Without a new version of the chunking rules, an unchanged page would be skipped for ever.
    file = tmp_path / "data" / "general" / PAGE
    file.parent.mkdir(parents=True)
    file.write_bytes(TEXT.encode())
    manifest = tmp_path / "manifest.csv"
    with manifest.open("w", newline="", encoding="utf-8") as output:
        csv.writer(output).writerows(
            [["source_path", "department", "sha256"], [PAGE, "general", CHECKSUM]]
        )

    store = ChunkStore(str(old_database))
    try:
        ingest(manifest, tmp_path / "data", store, max_removed_share=1.0)
        assert [chunk.section for chunk in store.get_chunks(KNOWN_DEPARTMENTS)] == ["Rules"]
    finally:
        store.close()


# --- The answer -------------------------------------------------------------------


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    path = str(tmp_path / "chunks.db")
    store = ChunkStore(path)
    store.replace_document(PAGE, [rules()])
    store.replace_document(PDF.document_id, [PDF])
    store.close()
    return path


class Provider:
    """Cites both chunks and claims a section of its own."""

    def generate(self, _prompt):
        cited = [CITED, PDF.chunk_id]
        return Completion(model_reply(*cited, section="Evil"), 4, 2)


def test_the_api_names_the_section_of_each_source(database):
    app = create_app(
        db_path=database,
        auth=TokenAuth("test-only-signing-secret-at-least-32-bytes", {"alice": (hashed("test-password"), "new_hire")}),
        client_factory=Provider,
    )
    with TestClient(app) as client:
        token = client.post("/auth/login", json={"username": "alice", "password": "test-password"}).json()["token"]
        reply = client.post("/ask", json={"question": "holiday"}, headers={"Authorization": f"Bearer {token}"})

    assert reply.json()["sources"] == [
        {"id": CITED, "title": "Leave", "section": "Rules", "page": None, "text": rules().text},
        {"id": PDF.chunk_id, "title": "leave", "section": None, "page": 4, "text": PDF.text},
    ]
    assert "Evil" not in reply.text


@pytest.mark.parametrize("answer", [[], ["--answer"]], ids=["search only", "with an answer"])
def test_the_command_line_names_the_section(database, capsys, answer):
    cli.main(["ask", "--role", "new_hire", "--db", database, *answer, "holiday"], client_factory=Provider)

    printed = capsys.readouterr().out.splitlines()
    assert f"Leave, section Rules \u2014 {CITED}" in printed
    assert f"leave, page 4 \u2014 {PDF.chunk_id}" in printed
