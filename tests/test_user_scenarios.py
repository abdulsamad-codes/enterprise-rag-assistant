"""Checks for realistic user, ingestion, and storage failure scenarios."""

import csv
import sqlite3
from pathlib import Path

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS, allowed_departments
from src.ingestion.chunking import Chunk
from src.ingestion.ingest import ingest
from src.retrieval.bm25 import BM25Index


@pytest.fixture
def store():
    database = ChunkStore(":memory:")
    try:
        yield database
    finally:
        database.close()


@pytest.mark.parametrize("role", ["new_hire", "hr", "finance", "engineer"])
@pytest.mark.parametrize("department", sorted(KNOWN_DEPARTMENTS))
def test_search_only_returns_documents_allowed_for_each_role(role, department):
    # Each document has the same query text, so only access policy decides visibility.
    chunk = Chunk("policy#000", "policy", department, "shared policy")
    results = BM25Index([chunk]).search("shared policy", allowed_departments(role))

    assert [chunk_id for chunk_id, _ in results] == (
        [chunk.chunk_id] if department in allowed_departments(role) else []
    )


def test_search_fills_requested_slots_after_masking_stronger_hidden_matches():
    chunks = [
        Chunk("hidden", "hidden", "finance", "leave leave leave leave"),
        Chunk("visible-a", "a", "people", "leave request"),
        Chunk("visible-b", "b", "general", "leave guide"),
    ]

    results = BM25Index(chunks).search("leave", allowed_departments("hr"), k=2)

    assert {chunk_id for chunk_id, _ in results} == {"visible-a", "visible-b"}


def test_search_does_not_expose_hidden_text_when_query_matches_only_hidden_document():
    chunks = [
        Chunk("private", "private", "finance", "confidential ledger"),
        Chunk("public", "public", "general", "office hours"),
    ]

    assert BM25Index(chunks).search("confidential ledger", allowed_departments("new_hire")) == []


@pytest.mark.parametrize("role", [None, [], {}, 0, True, "hr\n", "HR", " hr", "hr "])
def test_invalid_roles_fail_closed(role):
    with pytest.raises(ValueError):
        allowed_departments(role)


def test_store_persists_unicode_and_quotes_across_connections(tmp_path):
    path = str(tmp_path / "chunks.db")
    chunk = Chunk("a#000", "a", "people", "Café — employee's guide", "People’s guide")
    first = ChunkStore(path)
    try:
        first.replace_document("a", [chunk])
    finally:
        first.close()

    second = ChunkStore(path)
    try:
        assert second.get_chunks(frozenset({"people"})) == [chunk]
    finally:
        second.close()


def test_failed_insert_rolls_back_all_rows_of_replacement(store):
    original = Chunk("a#000", "a", "finance", "original")
    other = Chunk("b#000", "b", "people", "other")
    store.replace_document("a", [original])
    store.replace_document("b", [other])
    replacement = [
        Chunk("a#001", "a", "finance", "new"),
        Chunk("b#000", "a", "finance", "collision"),
    ]

    with pytest.raises(sqlite3.IntegrityError):
        store.replace_document("a", replacement)

    assert store.get_chunks(KNOWN_DEPARTMENTS) == [original, other]


def test_store_rejects_mismatched_document_without_deleting_existing_data(store):
    original = Chunk("a#000", "a", "finance", "original")
    store.replace_document("a", [original])

    with pytest.raises(ValueError):
        store.replace_document("a", [Chunk("b#000", "b", "finance", "wrong owner")])

    assert store.get_chunks(KNOWN_DEPARTMENTS) == [original]


def test_store_department_filter_rejects_sql_like_input(store):
    store.replace_document("a", [Chunk("a#000", "a", "finance", "private")])

    with pytest.raises(ValueError):
        store.get_chunks(frozenset({"finance", "people') OR 1=1 --"}))

    assert store.count() == 1


# One page for each department, at a path that the rules give to that department.
PAGES = {
    "engineering": "engineering/a.md",
    "finance": "finance/a.md",
    "general": "company/a.md",
    "onboarding": "people-group/general-onboarding/a.md",
    "people": "people-group/a.md",
}


@pytest.mark.parametrize("role", ["new_hire", "hr", "finance", "engineer"])
def test_cli_shows_only_the_callers_allowed_departments(tmp_path, role, capsys):
    db_path = str(tmp_path / "chunks.db")
    disk_store = ChunkStore(db_path)
    try:
        for department in sorted(KNOWN_DEPARTMENTS):
            path = PAGES[department]
            chunk = Chunk(f"{path}#000", path, department, "shared policy", department)
            disk_store.replace_document(path, [chunk])
    finally:
        disk_store.close()

    assert cli.main(["ask", "--role", role, "--db", db_path, "--k", "10", "shared"]) == 0
    captured = capsys.readouterr()
    for department in KNOWN_DEPARTMENTS:
        assert (f"{PAGES[department]}#000" in captured.out) == (department in allowed_departments(role))
    assert captured.err == ""


def test_cli_closes_store_when_ingestion_fails(monkeypatch):
    closed = []

    class FailingStore:
        def __init__(self, _path):
            pass

        def document_ids(self):
            return set()

        def close(self):
            closed.append(True)

    def fail_ingestion(*_args, **_kwargs):
        raise OSError("unreadable page")

    monkeypatch.setattr(cli, "ChunkStore", FailingStore)
    monkeypatch.setattr(cli, "ingest", fail_ingestion)

    # The command reports the failure rather than raising it, so what is checked here is
    # the guarantee this test was always about: the store is closed on the failing path.
    assert cli.main(["ingest", "--db", "unused.db"]) != 0
    assert closed == [True]


def test_cli_closes_store_when_reading_fails(tmp_path, monkeypatch):
    db_path = tmp_path / "chunks.db"
    db_path.touch()
    closed = []

    class FailingStore:
        def __init__(self, _path):
            pass

        def get_chunks(self, _departments):
            raise OSError("read failed")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(cli, "ChunkStore", FailingStore)

    with pytest.raises(OSError, match="read failed"):
        cli.main(["ask", "--role", "hr", "--db", str(db_path), "policy"])

    assert closed == [True]


def test_ingest_reports_missing_manifest_without_changing_store(store, tmp_path):
    original = Chunk("a#000", "a", "general", "existing")
    store.replace_document("a", [original])

    with pytest.raises(FileNotFoundError):
        ingest(tmp_path / "missing.csv", tmp_path / "data", store)

    assert store.get_chunks(KNOWN_DEPARTMENTS) == [original]


@pytest.mark.parametrize(
    "source, department",
    [
        ("finance/expenses.md", "../outside"),
        ("finance/../private.md", "finance"),
        ("security/private.md", "general"),
        ("finance/expenses.md", "general"),
    ],
)
def test_ingest_validates_manifest_paths_before_reading_pages(
    store, tmp_path, monkeypatch, source, department
):
    manifest = tmp_path / "manifest.csv"
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["source_path", "department", "sha256"])
        writer.writerow([source, department, "unused"])

    # Reject unsafe paths before attempting to read any file they point to.
    def unexpected_read(_path, *args, **kwargs):
        pytest.fail("An invalid manifest must be rejected before reading a page")

    monkeypatch.setattr(Path, "read_text", unexpected_read)
    with pytest.raises(ValueError):
        ingest(manifest, tmp_path / "data", store)

    assert store.count() == 0
