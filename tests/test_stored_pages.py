"""The page number is stored, and a database from before it is upgraded by `ingest`."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval.live_index import IndexUnavailable, LiveIndex
from tests.test_startup import environment, refusal  # noqa: F401 (environment is a fixture)

OLD = Chunk("finance/a.md#000", "finance/a.md", "finance", "expense form", "Expenses")
PDF = Chunk("finance/b.pdf#000", "finance/b.pdf", "finance", "travel rules", "b", 4)


@pytest.fixture
def old_database(tmp_path):
    """A database as version 3 of the chunking rules wrote it, without the page column."""
    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE chunks (
            chunk_id TEXT PRIMARY KEY, document_id TEXT NOT NULL,
            department TEXT NOT NULL, text TEXT NOT NULL, title TEXT
        );
        CREATE TABLE documents (
            document_id TEXT PRIMARY KEY, checksum TEXT NOT NULL, department TEXT NOT NULL
        );
        INSERT INTO chunks VALUES ('finance/a.md#000', 'finance/a.md', 'finance', 'expense form', 'Expenses');
        INSERT INTO documents VALUES ('finance/a.md', '3:abc', 'finance');
        """
    )
    connection.close()
    return path


def _columns(path):
    connection = sqlite3.connect(path)
    try:
        return [row[1] for row in connection.execute("PRAGMA table_info(chunks)")]
    finally:
        connection.close()


def test_the_page_is_stored_and_read_back(tmp_path):
    path = str(tmp_path / "chunks.db")
    store = ChunkStore(path)
    store.replace_document(OLD.document_id, [OLD])
    store.replace_document(PDF.document_id, [PDF])
    store.close()

    reader = ChunkStore(path, must_exist=True)
    try:
        assert reader.get_chunks(KNOWN_DEPARTMENTS) == [OLD, PDF]
        assert [chunk.page for chunk in reader.get_chunks(KNOWN_DEPARTMENTS)] == [None, 4]
    finally:
        reader.close()


def test_opening_an_old_database_for_writing_adds_the_column_and_keeps_everything(old_database):
    # Twice, because the second run finds the column already there.
    for _ in range(2):
        store = ChunkStore(str(old_database))
        try:
            assert store.get_chunks(KNOWN_DEPARTMENTS) == [OLD]
            assert store.get_document_state(OLD.document_id) == ("3:abc", "finance")
        finally:
            store.close()

    store = ChunkStore(str(old_database))
    try:
        store.replace_document(PDF.document_id, [PDF])
        assert store.get_chunks(KNOWN_DEPARTMENTS) == [OLD, PDF]
    finally:
        store.close()


def test_a_current_database_can_be_opened_while_another_program_writes(tmp_path):
    # The "ask" command opens it this way, also while "ingest" is running.
    path = str(tmp_path / "chunks.db")
    ChunkStore(path).close()
    writer = sqlite3.connect(path)
    writer.execute("BEGIN IMMEDIATE")
    try:
        store = ChunkStore(path)
        assert store.count() == 0
        store.close()
    finally:
        writer.close()


def test_the_service_refuses_an_old_database_and_leaves_it_alone(old_database, environment):  # noqa: F811
    message = refusal(create_app(db_path=str(old_database)))

    assert "ingest" in message
    # Only the ingest command changes a database. The service never does.
    assert "page" not in _columns(old_database)


def test_the_service_starts_once_the_database_is_upgraded(old_database, environment):  # noqa: F811
    ChunkStore(str(old_database)).close()

    with TestClient(create_app(db_path=str(old_database))) as client:
        assert client.get("/health/ready").json() == {"status": "ok"}


def test_the_index_refuses_an_old_database_without_naming_it(old_database):
    with pytest.raises(IndexUnavailable) as error:
        LiveIndex(old_database).get()

    assert "old.db" not in str(error.value) and "page" not in str(error.value)
