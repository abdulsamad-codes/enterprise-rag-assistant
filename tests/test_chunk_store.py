import pytest
import sqlite3

from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk


@pytest.fixture
def store():
    # Give each test an isolated in-memory database and close it afterward.
    chunk_store = ChunkStore(":memory:")
    yield chunk_store
    chunk_store.close()


def test_new_store_is_empty(store):
    assert store.count() == 0


def test_replace_document_stores_and_reads_back_chunks(store):
    chunks = [
        Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "first", "Expenses"),
        Chunk("finance/expenses.md#001", "finance/expenses.md", "finance", "second", "Expenses"),
        Chunk("finance/expenses.md#002", "finance/expenses.md", "finance", "third", "Expenses"),
    ]

    store.replace_document("finance/expenses.md", chunks)

    assert store.count() == 3
    assert store.get_chunks(frozenset({"finance"})) == chunks


def test_chunk_with_no_title_reads_back_as_none(store):
    chunk = Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "text")

    store.replace_document("finance/expenses.md", [chunk])

    read_back = store.get_chunks(frozenset({"finance"}))
    assert read_back == [chunk]
    assert read_back[0].title is None


def test_replacing_document_removes_old_chunks(store):
    original = [
        Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "first", "Expenses"),
        Chunk("finance/expenses.md#001", "finance/expenses.md", "finance", "second", "Expenses"),
        Chunk("finance/expenses.md#002", "finance/expenses.md", "finance", "third", "Expenses"),
    ]
    replacement = original[:2]

    store.replace_document("finance/expenses.md", original)
    store.replace_document("finance/expenses.md", replacement)

    assert store.count() == 2
    assert store.get_chunks(frozenset({"finance"})) == replacement


def test_replace_document_rejects_empty_chunks_without_deleting_existing_data(store):
    original = Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "old")
    store.replace_document("finance/expenses.md", [original])

    with pytest.raises(ValueError):
        store.replace_document("finance/expenses.md", [])

    assert store.get_chunks(frozenset({"finance"})) == [original]


def test_replacing_one_document_does_not_change_another(store):
    document_a = [
        Chunk("a.md#000", "a.md", "finance", "old a"),
    ]
    document_b = [
        Chunk("b.md#000", "b.md", "finance", "b first"),
        Chunk("b.md#001", "b.md", "finance", "b second"),
    ]
    replacement_a = [
        Chunk("a.md#000", "a.md", "finance", "new a"),
    ]

    store.replace_document("a.md", document_a)
    store.replace_document("b.md", document_b)
    store.replace_document("a.md", replacement_a)

    read_back = store.get_chunks(frozenset({"finance"}))
    assert read_back == [replacement_a[0], document_b[0], document_b[1]]


def test_get_chunks_filters_by_department(store):
    engineering = Chunk("engineering.md#000", "engineering.md", "engineering", "engineering")
    finance = Chunk("finance.md#000", "finance.md", "finance", "fina nce")
    people = Chunk("people.md#000", "people.md", "people", "people")

    store.replace_document("engineering.md", [engineering])
    store.replace_document("finance.md", [finance])
    store.replace_document("people.md", [people])

    assert store.get_chunks(frozenset({"finance"})) == [finance]


def test_get_chunks_returns_stable_document_and_chunk_order(store):
    chunks = [
        Chunk("b.md#001", "b.md", "finance", "b second"),
        Chunk("a.md#000", "a.md", "finance", "a first"),
        Chunk("b.md#000", "b.md", "finance", "b first"),
    ]

    store.replace_document("b.md", [chunks[0], chunks[2]])
    store.replace_document("a.md", [chunks[1]])

    assert store.get_chunks(frozenset({"finance"})) == [
        chunks[1],
        chunks[2],
        chunks[0],
    ]


def test_get_chunks_with_empty_departments_returns_empty(store):
    chunk = Chunk("finance.md#000", "finance.md", "finance", "finance")
    store.replace_document("finance.md", [chunk])

    assert store.get_chunks(frozenset()) == []


@pytest.mark.parametrize(
    "departments",
    [
        frozenset({"Finance"}),
        frozenset({"hr"}),
        frozenset({"finance", "hr"}),
    ],
)
def test_get_chunks_rejects_unknown_departments(store, departments):
    with pytest.raises(ValueError):
        store.get_chunks(departments)


def test_replace_document_rolls_back_duplicate_chunk_id(store):
    original = Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "old")
    duplicates = [
        Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "first"),
        Chunk("finance/expenses.md#000", "finance/expenses.md", "finance", "second"),
    ]

    store.replace_document("finance/expenses.md", [original])

    with pytest.raises(sqlite3.IntegrityError):
        store.replace_document("finance/expenses.md", duplicates)

    assert store.get_chunks(frozenset({"finance"})) == [original]


def test_replace_document_rejects_mismatched_document_id(store):
    mismatched = Chunk("b.md#000", "b.md", "finance", "text")

    with pytest.raises(ValueError):
        store.replace_document("a.md", [mismatched])

    assert store.count() == 0


def test_replace_document_rejects_unknown_department(store):
    unknown = Chunk("finance/expenses.md#000", "finance/expenses.md", "Finance", "text")

    with pytest.raises(ValueError):
        store.replace_document("finance/expenses.md", [unknown])

    assert store.count() == 0
