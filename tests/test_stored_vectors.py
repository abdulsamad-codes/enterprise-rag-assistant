"""Vectors live beside their chunks, so a page never leaves its vectors behind.

docs/09-embeddings-design.md, section 4. Only the standard library is used: numpy is not part
of the main requirements.
"""

import sqlite3

import pytest

from src.core.chunk_store import VECTOR_LENGTH, ChunkStore, PageVectors
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk

V1 = "model-a:1"
V2 = "model-b:1"

LEAVE = "people/leave.md"
TRAVEL = "finance/travel.md"

CHUNK_COLUMNS = ["chunk_id", "document_id", "department", "text", "title", "page", "section"]
DOCUMENT_COLUMNS = ["document_id", "checksum", "department"]


def chunks_of(document_id, *texts):
    department = document_id.split("/")[0]
    return [
        Chunk(f"{document_id}#{number:03d}", document_id, department, text)
        for number, text in enumerate(texts)
    ]


def vector(value):
    # Halves and quarters are exact in 32 bits, so they read back unchanged.
    return [value, -0.25] + [0.5] * (VECTOR_LENGTH - 2)


def page(document_id, checksum, *values):
    return PageVectors(
        document_id,
        checksum,
        {f"{document_id}#{number:03d}": vector(value) for number, value in enumerate(values)},
    )


def read(store, departments=KNOWN_DEPARTMENTS, version=V1):
    return {key: list(value) for key, value in store.get_vectors(departments, version).items()}


def sql(path, statement):
    """Run one statement as another program would, outside the class under test."""
    connection = sqlite3.connect(path)
    try:
        with connection:
            return connection.execute(statement).fetchall()
    finally:
        connection.close()


def columns(path, table):
    return [row[1] for row in sql(path, f"PRAGMA table_info({table})")]


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "chunks.db")


@pytest.fixture
def store(path):
    """Two pages in two departments, both with vectors of version V1."""
    chunk_store = ChunkStore(path, vectors=True)
    chunk_store.replace_document(LEAVE, chunks_of(LEAVE, "ask early", "ask again"), checksum="l1")
    chunk_store.replace_document(TRAVEL, chunks_of(TRAVEL, "keep receipts"), checksum="t1")
    chunk_store.save_vectors([page(LEAVE, "l1", 1.0, 2.0), page(TRAVEL, "t1", 3.0)], V1)
    yield chunk_store
    chunk_store.close()


EVERYTHING = {
    f"{TRAVEL}#000": vector(3.0),
    f"{LEAVE}#000": vector(1.0),
    f"{LEAVE}#001": vector(2.0),
}


# ---------- Saving and reading ----------


def test_vectors_survive_reopening_the_database(store, path):
    store.close()

    reader = ChunkStore(path, must_exist=True)
    try:
        assert read(reader) == EVERYTHING
        # The same order as the chunks, so both can be lined up without sorting.
        assert list(read(reader)) == [c.chunk_id for c in reader.get_chunks(KNOWN_DEPARTMENTS)]
    finally:
        reader.close()


@pytest.mark.parametrize(
    ("departments", "expected"),
    [
        ({"people"}, {f"{LEAVE}#000", f"{LEAVE}#001"}),
        ({"finance"}, {f"{TRAVEL}#000"}),
        ({"people", "finance"}, set(EVERYTHING)),
        ({"engineering"}, set()),
        (set(), set()),
    ],
    ids=["people", "finance", "both", "nothing stored", "none asked for"],
)
def test_only_the_departments_asked_for_are_read(store, departments, expected):
    assert set(read(store, frozenset(departments))) == expected


@pytest.mark.parametrize("departments", [{"hr"}, {"People"}, {"people", "hr"}])
def test_an_unknown_department_is_an_error(store, departments):
    with pytest.raises(ValueError, match="Unknown departments"):
        store.get_vectors(frozenset(departments), V1)


def test_vectors_of_another_version_are_never_read(store):
    store.save_vectors([page(TRAVEL, "t1", 4.0)], V2)

    # Numbers from two models cannot be compared, so the two are never mixed.
    assert read(store, version=V1) == {k: v for k, v in EVERYTHING.items() if LEAVE in k}
    assert read(store, version=V2) == {f"{TRAVEL}#000": vector(4.0)}


# ---------- Replacing and deleting a page ----------


def test_replacing_a_page_removes_its_vectors_and_no_others(store, path):
    # The same chunk ID with new text: the old vector would describe a withdrawn text.
    store.replace_document(LEAVE, chunks_of(LEAVE, "new rule"), checksum="l2")

    assert set(read(store)) == {f"{TRAVEL}#000"}
    assert store.pages_without_vectors(V1) == [(LEAVE, "l2")]
    assert sql(path, "SELECT chunk_id FROM chunks WHERE vector IS NOT NULL") == [(f"{TRAVEL}#000",)]


def test_deleting_a_page_removes_its_vectors_and_no_others(store):
    store.delete_document(LEAVE)

    assert set(read(store)) == {f"{TRAVEL}#000"}
    # Bringing the page back must not bring its old vectors back.
    store.replace_document(LEAVE, chunks_of(LEAVE, "ask early", "ask again"), checksum="l1")
    assert set(read(store)) == {f"{TRAVEL}#000"}


@pytest.mark.parametrize(
    ("failing_step", "change"),
    [
        ("INSERT", lambda s: s.replace_document(LEAVE, chunks_of(LEAVE, "new"), checksum="l2")),
        ("DELETE", lambda s: s.delete_document(LEAVE)),
    ],
    ids=["replace", "delete"],
)
def test_a_change_that_fails_at_its_last_step_keeps_text_and_vectors(
    store, path, failing_step, change
):
    before = store.get_chunks(KNOWN_DEPARTMENTS)
    # The documents table is written last, so everything before it has already happened.
    sql(
        path,
        f"CREATE TRIGGER broken BEFORE {failing_step} ON documents "
        "BEGIN SELECT RAISE(FAIL, 'simulated failure'); END",
    )

    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        change(store)

    assert store.get_chunks(KNOWN_DEPARTMENTS) == before
    assert read(store) == EVERYTHING
    assert store.pages_without_vectors(V1) == []


def test_a_page_changed_while_embeddings_are_off_loses_its_vectors(store, path):
    store.close()
    off = ChunkStore(path)
    off.replace_document(LEAVE, chunks_of(LEAVE, "new rule"), checksum="l2")
    off.close()

    on = ChunkStore(path, vectors=True)
    try:
        assert set(read(on)) == {f"{TRAVEL}#000"}
        assert on.pages_without_vectors(V1) == [(LEAVE, "l2")]
    finally:
        on.close()


# ---------- What is refused ----------


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [0.5] * (VECTOR_LENGTH - 1),
        [0.5] * (VECTOR_LENGTH + 1),
        [float("nan")] + [0.5] * (VECTOR_LENGTH - 1),
        [0.5] * (VECTOR_LENGTH - 1) + [float("inf")],
        [float("-inf")] + [0.5] * (VECTOR_LENGTH - 1),
        # Fits in Python's 64 bits, but becomes infinite in the 32 bits that are stored.
        [1e39] + [0.5] * (VECTOR_LENGTH - 1),
        ["0.5"] * VECTOR_LENGTH,
        [None] * VECTOR_LENGTH,
        None,
    ],
    ids=["empty", "short", "long", "nan", "inf", "-inf", "too large", "text", "None", "no vector"],
)
def test_a_bad_vector_is_refused_and_nothing_of_the_group_is_saved(store, bad):
    good = page(TRAVEL, "t1", 9.0)
    spoiled = page(LEAVE, "l1", 9.0, 9.0)
    spoiled.vectors[f"{LEAVE}#001"] = bad

    # The good page comes first, so it has been handled by the time the bad one is seen.
    with pytest.raises(ValueError, match="people/leave.md#001"):
        store.save_vectors([good, spoiled], V2)

    assert read(store) == EVERYTHING
    assert read(store, version=V2) == {}


@pytest.mark.parametrize(
    "wrong",
    [
        page(LEAVE, "l1", 9.0),
        page(LEAVE, "l1", 9.0, 9.0, 9.0),
        PageVectors(LEAVE, "l1", {}),
        PageVectors(LEAVE, "l1", {f"{LEAVE}#000": vector(9.0), f"{TRAVEL}#000": vector(9.0)}),
        # Replaced since it was read: the vectors describe the earlier text.
        page(LEAVE, "l0", 9.0, 9.0),
        page("people/gone.md", "g1", 9.0),
    ],
    ids=["one missing", "one too many", "none", "another page's chunk", "changed page", "deleted"],
)
def test_vectors_that_do_not_fit_the_stored_page_are_refused(store, wrong):
    with pytest.raises(ValueError, match=wrong.document_id):
        store.save_vectors([page(TRAVEL, "t1", 9.0), wrong], V2)

    assert read(store) == EVERYTHING
    assert read(store, version=V2) == {}
    assert store.document_ids() == {LEAVE, TRAVEL}


@pytest.mark.parametrize("version", ["", None])
def test_an_empty_version_is_refused(store, version):
    with pytest.raises(ValueError, match="version"):
        store.save_vectors([page(TRAVEL, "t1", 9.0)], version)
    # Asking for "no version" must not match pages that have no vectors.
    with pytest.raises(ValueError, match="version"):
        store.get_vectors(KNOWN_DEPARTMENTS, version)
    with pytest.raises(ValueError, match="version"):
        store.pages_without_vectors(version)


@pytest.mark.parametrize("damage", ["X'00'", "X''", "NULL", "'text'"])
def test_a_damaged_stored_vector_is_an_error(store, path, damage):
    # Read in one block, a short vector would shift all later ones onto the wrong chunks.
    sql(path, f"UPDATE chunks SET vector = {damage} WHERE chunk_id = '{LEAVE}#000'")

    with pytest.raises(ValueError, match="people/leave.md#000"):
        store.get_vectors(KNOWN_DEPARTMENTS, V1)


def test_another_program_can_write_while_the_vectors_are_being_made(store, path):
    def slow_pages():
        # The model runs here, for minutes on a first run.
        yield page(LEAVE, "l1", 9.0, 9.0)
        # No waiting: if the database is locked now, this fails at once.
        writer = sqlite3.connect(path, timeout=0)
        try:
            with writer:
                writer.execute("UPDATE chunks SET title = 'Trips' WHERE document_id = ?", (TRAVEL,))
        finally:
            writer.close()
        yield page(TRAVEL, "t1", 9.0)

    store.save_vectors(slow_pages(), V2)

    assert set(read(store, version=V2)) == set(EVERYTHING)
    assert [chunk.title for chunk in store.get_chunks(frozenset({"finance"}))] == ["Trips"]


# ---------- Which pages still need vectors ----------


def test_an_interrupted_run_continues_with_the_pages_that_are_left(store):
    assert store.pages_without_vectors(V1) == []
    # A new model: every page is due again, in a fixed order.
    assert store.pages_without_vectors(V2) == [(TRAVEL, "t1"), (LEAVE, "l1")]

    store.save_vectors([page(TRAVEL, "t1", 4.0)], V2)

    # The run stops here. The next one sees only what is left.
    assert store.pages_without_vectors(V2) == [(LEAVE, "l1")]


def test_a_page_stored_without_a_checksum_is_due_and_cannot_get_vectors(store):
    # Its text cannot be identified, so nothing could show that a vector belongs to it.
    store.replace_document(LEAVE, chunks_of(LEAVE, "ask early"))

    assert store.pages_without_vectors(V1) == [(LEAVE, None)]
    with pytest.raises(ValueError, match=LEAVE):
        store.save_vectors([page(LEAVE, None, 9.0)], V1)


# ---------- Older databases, and embeddings switched off ----------


@pytest.fixture(params=["before pages", "today"])
def older(request, path):
    """A database from before vectors, as two earlier versions wrote it."""
    if request.param == "today":
        old = ChunkStore(path)
        old.replace_document(LEAVE, chunks_of(LEAVE, "ask early"), checksum="l1")
        old.close()
        return path
    connection = sqlite3.connect(path)
    connection.executescript(
        f"""
        CREATE TABLE chunks (
            chunk_id TEXT PRIMARY KEY, document_id TEXT NOT NULL,
            department TEXT NOT NULL, text TEXT NOT NULL, title TEXT
        );
        CREATE TABLE documents (
            document_id TEXT PRIMARY KEY, checksum TEXT NOT NULL, department TEXT NOT NULL
        );
        INSERT INTO chunks VALUES ('{LEAVE}#000', '{LEAVE}', 'people', 'ask early', NULL);
        INSERT INTO documents VALUES ('{LEAVE}', 'l1', 'people');
        """
    )
    connection.close()
    return path


def test_an_older_database_opens_and_every_page_is_due(older):
    # Twice, because the second time the columns are already there.
    for _ in range(2):
        store = ChunkStore(older, vectors=True)
        try:
            assert store.get_chunks(KNOWN_DEPARTMENTS) == chunks_of(LEAVE, "ask early")
            assert store.get_document_state(LEAVE) == ("l1", "people")
            assert store.pages_without_vectors(V1) == [(LEAVE, "l1")]
            assert read(store) == {}
        finally:
            store.close()

    store = ChunkStore(older, vectors=True)
    try:
        store.save_vectors([page(LEAVE, "l1", 1.0)], V1)
        assert read(store) == {f"{LEAVE}#000": vector(1.0)}
    finally:
        store.close()


def test_with_embeddings_off_no_column_is_added(older):
    ChunkStore(older).close()

    assert columns(older, "chunks") == CHUNK_COLUMNS
    assert columns(older, "documents") == DOCUMENT_COLUMNS


def test_with_embeddings_off_a_new_database_is_the_same_as_today(path):
    store = ChunkStore(path)
    store.replace_document(LEAVE, chunks_of(LEAVE, "ask early"), checksum="l1")
    store.close()

    assert columns(path, "chunks") == CHUNK_COLUMNS
    assert columns(path, "documents") == DOCUMENT_COLUMNS
    assert sql(path, "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name") == [
        ("chunks",),
        ("documents",),
    ]


def test_switching_embeddings_off_keeps_the_vectors_already_stored(store, path):
    store.close()
    ChunkStore(path).close()

    on = ChunkStore(path, vectors=True)
    try:
        assert read(on) == EVERYTHING
    finally:
        on.close()


def test_a_reader_never_changes_an_older_database(older):
    before = columns(older, "chunks"), columns(older, "documents")

    # Only ingestion upgrades a database. The service gets a database error and refuses to start.
    reader = ChunkStore(older, must_exist=True, vectors=True)
    try:
        with pytest.raises(sqlite3.Error):
            reader.pages_without_vectors(V1)
        with pytest.raises(sqlite3.Error):
            reader.get_vectors(KNOWN_DEPARTMENTS, V1)
    finally:
        reader.close()

    assert (columns(older, "chunks"), columns(older, "documents")) == before


def test_a_database_with_vectors_can_be_opened_while_another_program_writes(store, path):
    # The "ask" command opens it this way, also while "ingest" is running.
    writer = sqlite3.connect(path)
    writer.execute("BEGIN IMMEDIATE")
    try:
        other = ChunkStore(path, vectors=True)
        assert read(other) == EVERYTHING
        other.close()
    finally:
        writer.close()
