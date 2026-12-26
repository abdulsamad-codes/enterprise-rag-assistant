"""A failed command says what is wrong in our words and leaves nothing new behind.

SQLite's own message is never shown: it can quote names from inside the database.
"""

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk

TEXT = "# Expenses\nKeep every receipt.\n"
CHECKSUM = hashlib.sha256(TEXT.encode()).hexdigest()
PAGE = "finance/expenses.md"
HEADER = "source_path,department,sha256\n"
GOOD_ROW = f"{PAGE},finance,{CHECKSUM}\n"


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A folder with a correct manifest and its one page, used as the current folder."""
    monkeypatch.chdir(tmp_path)
    page = tmp_path / "data" / "finance" / PAGE
    page.parent.mkdir(parents=True)
    page.write_text(TEXT, encoding="utf-8", newline="")
    (tmp_path / "docs").mkdir()
    (tmp_path / cli.MANIFEST_PATH).write_text(HEADER + GOOD_ROW, encoding="utf-8")
    return tmp_path


def _remove_data(project):
    (project / "data").rename(project / "elsewhere")


def _store(path, *document_ids):
    store = ChunkStore(str(path))
    try:
        for name in document_ids:
            store.replace_document(name, [Chunk(f"{name}#000", name, "finance", "receipt")])
    finally:
        store.close()


def _document_ids(path):
    store = ChunkStore(str(path), must_exist=True)
    try:
        return store.document_ids()
    finally:
        store.close()


def _error(capsys, *arguments):
    """Run a command that must fail, and return the one line it writes to stderr."""
    assert cli.main(list(arguments)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error: ") and captured.err.count("\n") == 1
    return captured.err


# --- A missing data folder --------------------------------------------------------


def test_a_missing_data_folder_is_named_when_the_database_would_be_inside_it(project, capsys):
    # The default database is data/chunks.db, so this is what a fresh copy of the project does.
    _remove_data(project)

    error = _error(capsys, "ingest")

    assert "no data folder at data" in error
    assert "database" not in error
    assert not (project / "data").exists()


def test_a_missing_data_folder_leaves_no_new_database(project, capsys):
    _remove_data(project)

    assert "no data folder at data" in _error(capsys, "ingest", "--db", "chunks.db")
    assert not (project / "chunks.db").exists()


def test_a_missing_data_folder_does_not_delay_a_removal(project, capsys):
    # Withdrawn access must not wait until someone repairs the folder.
    _store("chunks.db", PAGE, "finance/withdrawn.md")
    _remove_data(project)

    _error(capsys, "ingest", "--db", "chunks.db", "--max-removed-share", "0.5")

    assert _document_ids("chunks.db") == {PAGE}


# --- A run that stores nothing leaves no new database -----------------------------

REFUSED = {
    "wrong header": "wrong,headers\n",
    "no pages": HEADER,
    "wrong department": f"{HEADER}{PAGE},general,{CHECKSUM}\n",
    "wrong checksum": f"{HEADER}{PAGE},finance,{'0' * 64}\n",
    "missing page": f"{HEADER}finance/absent.md,finance,{CHECKSUM}\n",
}


@pytest.mark.parametrize("manifest", REFUSED.values(), ids=REFUSED)
def test_a_refused_run_leaves_no_new_database(project, capsys, manifest):
    (project / cli.MANIFEST_PATH).write_text(manifest, encoding="utf-8")

    _error(capsys, "ingest", "--db", "chunks.db")

    # An empty database would make every later question look unanswered.
    assert not (project / "chunks.db").exists()


def test_a_refused_run_keeps_a_database_that_was_there(project, capsys):
    _store("chunks.db", PAGE)
    _store("empty.db")
    (project / cli.MANIFEST_PATH).write_text(HEADER, encoding="utf-8")

    _error(capsys, "ingest", "--db", "chunks.db")
    _error(capsys, "ingest", "--db", "empty.db")

    assert _document_ids("chunks.db") == {PAGE}
    assert _document_ids("empty.db") == set()


def test_a_first_run_with_a_missing_page_leaves_no_database(project, capsys):
    rows = f"{GOOD_ROW}finance/later.md,finance,{CHECKSUM}\n"
    (project / cli.MANIFEST_PATH).write_text(HEADER + rows, encoding="utf-8")

    _error(capsys, "ingest", "--db", "chunks.db")

    # Nothing was saved, not even the good page (FR-24), so the empty file goes too.
    assert not (project / "chunks.db").exists()


# --- A database file that cannot be used ------------------------------------------


def _text(path):
    path.write_bytes(b"This is not a SQLite database." * 50)


def _other_tables(path):
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE chunks (salary_list TEXT)")
    connection.commit()
    connection.close()


def _folder(path):
    path.mkdir()


@pytest.mark.parametrize(
    "command, spoil",
    [("ingest", _text), ("ingest", _other_tables), ("ingest", _folder), ("ask", _text), ("ask", _other_tables)],
)
def test_an_unusable_database_is_reported_in_our_words(project, capsys, command, spoil):
    spoil(project / "broken.db")
    arguments = ["ingest"] if command == "ingest" else ["ask", "--role", "finance", "receipt"]

    # The whole text is compared, so nothing from SQLite can be added to it.
    assert _error(capsys, *arguments, "--db", "broken.db") == "error: broken.db is not a readable database\n"


def test_an_unusable_database_is_not_deleted(project, capsys):
    _text(project / "broken.db")
    before = (project / "broken.db").read_bytes()

    _error(capsys, "ingest", "--db", "broken.db")

    assert (project / "broken.db").read_bytes() == before


# --- A manifest that cannot be read -----------------------------------------------


def test_a_manifest_with_an_extremely_long_field_is_reported_in_our_words(project, capsys):
    row = f"finance/{'x' * 140_000}.md,finance,{CHECKSUM}\n"
    (project / cli.MANIFEST_PATH).write_text(HEADER + row, encoding="utf-8")

    error = _error(capsys, "ingest", "--db", "chunks.db")

    assert error == f"error: {cli.MANIFEST_PATH} is not a valid CSV file, or one of its fields is too long\n"
    assert not (project / "chunks.db").exists()


@pytest.mark.parametrize("encoding", ["utf-16", "cp1252"])  # Two ways a spreadsheet saves it.
def test_a_manifest_that_is_not_utf_8_is_reported_in_our_words(project, capsys, encoding):
    row = f"finance/r\u00e9sum\u00e9.md,finance,{CHECKSUM}\n"
    (project / cli.MANIFEST_PATH).write_bytes((HEADER + row).encode(encoding))

    error = _error(capsys, "ingest", "--db", "chunks.db")

    assert error == f"error: {cli.MANIFEST_PATH} is not UTF-8 text\n"
    assert not (project / "chunks.db").exists()


def test_a_page_that_is_not_utf_8_is_not_blamed_on_the_manifest(project, capsys):
    content = "r\u00e9sum\u00e9".encode("cp1252")
    (project / "data" / "finance" / PAGE).write_bytes(content)
    row = f"{PAGE},finance,{hashlib.sha256(content).hexdigest()}\n"
    (project / cli.MANIFEST_PATH).write_text(HEADER + row, encoding="utf-8")

    error = _error(capsys, "ingest", "--db", "chunks.db")

    assert error == f"error: a page listed in {cli.MANIFEST_PATH} is not UTF-8 text\n"


# --- A database that another program is using -------------------------------------

IN_USE = "error: chunks.db is in use by another program; try again when it has finished\n"
ASK = ("ask", "--role", "finance", "receipt")


@pytest.fixture
def no_waiting(monkeypatch):
    """SQLite waits five seconds for a lock by default; these tests need not."""
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connect(*args, **{**kwargs, "timeout": 0}))


@pytest.fixture
def other_program(project, no_waiting):
    """A second connection to a filled chunks.db; what it holds is released afterwards."""
    _store("chunks.db", PAGE)
    connection = sqlite3.connect("chunks.db", isolation_level=None)
    yield connection
    connection.close()


# EXCLUSIVE stops us when the file is opened, IMMEDIATE only when we first write.
@pytest.mark.parametrize(
    "lock, arguments",
    [("EXCLUSIVE", ("ingest",)), ("IMMEDIATE", ("ingest",)), ("EXCLUSIVE", ASK)],
)
def test_a_locked_database_is_reported_as_in_use(other_program, capsys, lock, arguments):
    other_program.execute(f"BEGIN {lock}")

    assert _error(capsys, *arguments, "--db", "chunks.db") == IN_USE

    other_program.execute("ROLLBACK")
    assert _document_ids("chunks.db") == {PAGE}


def test_a_database_locked_after_ask_opened_it_is_reported_as_in_use(other_program, capsys, monkeypatch):
    get_chunks = ChunkStore.get_chunks

    def locked_first(store, departments):
        other_program.execute("BEGIN EXCLUSIVE")
        return get_chunks(store, departments)

    monkeypatch.setattr(ChunkStore, "get_chunks", locked_first)

    assert _error(capsys, *ASK, "--db", "chunks.db") == IN_USE


def test_the_error_code_decides_and_not_the_message(project, capsys, monkeypatch):
    def fail(code):
        def ingest(*args, **kwargs):
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = code
            raise error

        monkeypatch.setattr(cli, "ingest", ingest)
        return _error(capsys, "ingest", "--db", "chunks.db")

    # The detailed codes carry the main one in their lowest byte.
    assert fail(sqlite3.SQLITE_BUSY_SNAPSHOT) == IN_USE
    assert fail(sqlite3.SQLITE_LOCKED) == IN_USE
    assert fail(sqlite3.SQLITE_CORRUPT) == "error: chunks.db is not a readable database\n"


# --- Only our own empty database is ever deleted ----------------------------------


@pytest.fixture
def deleted(monkeypatch):
    """The names of files the command tried to delete, also where Windows would refuse."""
    names = []
    unlink = Path.unlink

    def record(path, *args, **kwargs):
        names.append(path.name)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", record)
    return names


def _fail_after(monkeypatch, action):
    """Make ingestion do `action` with the store and then refuse the manifest."""

    def ingest(_manifest, _data, store, **_options):
        action(store)
        raise ValueError("refused")

    monkeypatch.setattr(cli, "ingest", ingest)


def test_side_files_of_the_new_database_are_deleted_with_it(project, capsys, monkeypatch):
    def leave_a_journal(store):
        store._connection.execute("PRAGMA journal_mode=PERSIST")
        store.replace_document(PAGE, [Chunk(f"{PAGE}#000", PAGE, "finance", "receipt")])
        store.delete_document(PAGE)
        assert Path("chunks.db-journal").exists()

    _fail_after(monkeypatch, leave_a_journal)

    _error(capsys, "ingest", "--db", "chunks.db")

    assert list(project.glob("chunks.db*")) == []


def test_side_files_that_were_there_before_are_kept(project, capsys):
    (project / "chunks.db-shm").write_bytes(b"not ours")

    _error(capsys, "ingest", "--db", "chunks.db", "--max-removed-share", "2")

    assert [path.name for path in project.glob("chunks.db*")] == ["chunks.db-shm"]


@pytest.mark.parametrize("table", ["chunks", "documents"])
def test_a_new_database_with_anything_stored_is_kept(project, capsys, monkeypatch, deleted, table):
    # Either table alone counts as a document, as it does in ChunkStore.document_ids.
    def store_one_row(store):
        store.replace_document(PAGE, [Chunk(f"{PAGE}#000", PAGE, "finance", "x")], checksum="1")
        store._connection.execute(f"DELETE FROM {'documents' if table == 'chunks' else 'chunks'}")
        store._connection.commit()

    _fail_after(monkeypatch, store_one_row)

    _error(capsys, "ingest", "--db", "chunks.db")

    assert deleted == []
    assert _document_ids("chunks.db") == {PAGE}


def test_a_new_database_another_program_is_writing_to_is_kept(
    project, capsys, monkeypatch, no_waiting, deleted
):
    others = []

    def someone_else_writes(_store):
        connection = sqlite3.connect("chunks.db", isolation_level=None)
        connection.execute("BEGIN IMMEDIATE")
        # Not committed yet, so the database still looks empty to everyone else.
        connection.execute("INSERT INTO documents VALUES ('theirs.md', '1', 'finance')")
        others.append(connection)

    _fail_after(monkeypatch, someone_else_writes)

    _error(capsys, "ingest", "--db", "chunks.db")
    assert deleted == []

    others[0].execute("COMMIT")
    others[0].close()
    assert _document_ids("chunks.db") == {"theirs.md"}


def test_a_database_another_program_created_first_is_kept(project, capsys, monkeypatch, deleted):
    # It appears after our checks and before we open it, so it is empty but not ours.
    is_file = Path.is_file

    def create_during_the_first_check(path):
        if path == cli.MANIFEST_PATH and not Path("chunks.db").exists():
            _store("chunks.db")
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", create_during_the_first_check)

    _error(capsys, "ingest", "--db", "chunks.db", "--max-removed-share", "2")

    assert deleted == []
    assert _document_ids("chunks.db") == set()


def test_a_file_that_cannot_be_deleted_does_not_hide_the_reason(project, capsys, monkeypatch):
    def refuse(path, *args, **kwargs):
        raise PermissionError("held open")

    monkeypatch.setattr(Path, "unlink", refuse)

    assert "max_removed_share" in _error(capsys, "ingest", "--db", "chunks.db", "--max-removed-share", "2")


def test_an_in_memory_database_leaves_no_file(project, capsys, monkeypatch):
    opened = []
    system_open = os.open

    def record(path, *args, **kwargs):
        opened.append(str(path))
        return system_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", record)

    assert cli.main(["ingest", "--db", ":memory:"]) == 0

    # Windows refuses this file name and Linux does not, so the attempt itself is checked.
    assert ":memory:" not in opened
    assert sorted(path.name for path in project.iterdir()) == ["data", "docs"]


def test_a_successful_run_keeps_its_database_even_when_every_page_is_empty(project, capsys):
    (project / "data" / "finance" / PAGE).write_bytes(b"")
    row = f"{PAGE},finance,{hashlib.sha256(b'').hexdigest()}\n"
    (project / cli.MANIFEST_PATH).write_text(HEADER + row, encoding="utf-8")

    assert cli.main(["ingest", "--db", "chunks.db"]) == 0

    assert _document_ids("chunks.db") == set()


def test_a_new_database_that_could_not_be_opened_leaves_no_empty_file(project, capsys, monkeypatch):
    def fail(_path):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(cli, "ChunkStore", fail)

    assert _error(capsys, "ingest", "--db", "chunks.db") == "error: chunks.db is not a readable database\n"
    assert list(project.glob("chunks.db*")) == []


def test_an_unreadable_manifest_is_reported_in_our_words(project, capsys, monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError("held open")

    monkeypatch.setattr(Path, "read_text", refuse)

    assert _error(capsys, "ingest", "--db", "chunks.db") == f"error: {cli.MANIFEST_PATH} cannot be read\n"
