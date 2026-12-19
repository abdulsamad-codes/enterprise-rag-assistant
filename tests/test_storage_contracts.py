"""Contracts for document replacement and database lifetime."""

import sqlite3

import pytest

from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk


def test_reclassification_removes_the_old_department_label():
    store = ChunkStore(":memory:")
    old = Chunk("a#000", "a", "finance", "old")
    new = Chunk("a#000", "a", "people", "new")
    try:
        store.replace_document("a", [old])
        store.replace_document("a", [new])

        assert store.get_chunks(frozenset({"finance"})) == []
        assert store.get_chunks(frozenset({"people"})) == [new]
    finally:
        store.close()


def test_replacement_preserves_other_documents_in_the_same_department():
    store = ChunkStore(":memory:")
    first = Chunk("a#000", "a", "finance", "old")
    other = Chunk("b#000", "b", "finance", "keep")
    new = Chunk("a#001", "a", "finance", "new")
    try:
        store.replace_document("a", [first])
        store.replace_document("b", [other])
        store.replace_document("a", [new])

        assert store.get_chunks(KNOWN_DEPARTMENTS) == [new, other]
    finally:
        store.close()


def test_closed_store_releases_its_connection():
    store = ChunkStore(":memory:")
    store.close()

    # SQLite rejects operations after the connection has been closed.
    with pytest.raises(sqlite3.ProgrammingError):
        store.count()


def test_invalid_replacement_leaves_other_departments_untouched():
    store = ChunkStore(":memory:")
    first = Chunk("a#000", "a", "finance", "keep")
    other = Chunk("b#000", "b", "people", "also keep")
    try:
        store.replace_document("a", [first])
        store.replace_document("b", [other])

        with pytest.raises(ValueError):
            store.replace_document("a", [Chunk("a#001", "a", "unknown", "bad")])

        assert store.get_chunks(KNOWN_DEPARTMENTS) == [first, other]
    finally:
        store.close()
