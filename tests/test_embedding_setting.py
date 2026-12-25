"""Search by meaning is switched on by one setting, and without it nothing changes.

docs/09-embeddings-design.md, sections 5 and 6. These tests need none of the model's packages.
The ones that search with vectors are in test_embedding_service.py.
"""

import os
import sqlite3
import subprocess
import sys
import textwrap
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.core.chunk_store import ChunkStore, PageVectors
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval import embeddings
from src.retrieval.bm25 import BM25Index
from src.retrieval.embeddings import EmbeddingModelError, embedding_model
from src.retrieval.live_index import LiveIndex
from tests.test_embedding_ingest import Corpus, FakeModel
from tests.test_startup import NoAnswer, WORKING, environment, refusal  # noqa: F401
from tests.vectors import vector

ROOT = Path(__file__).resolve().parents[1]
ENABLED, FOLDER = "EMBEDDINGS_ENABLED", "EMBEDDINGS_MODEL_DIR"
PACKAGES = ("numpy", "onnxruntime", "tokenizers")
OLD, NEW = vector(1, 2, 3, 4), vector(5, 6, 7, 8)


@pytest.fixture(autouse=True)
def unset(monkeypatch):
    monkeypatch.delenv(ENABLED, raising=False)
    monkeypatch.delenv(FOLDER, raising=False)


@pytest.fixture
def made(monkeypatch):
    """Replaces the model class, and lists the folder of each model that is made."""
    folders = []

    def make(folder):
        folders.append(folder)
        return FakeModel()

    monkeypatch.setattr(embeddings, "EmbeddingModel", make)
    return folders


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "zebra-folder.db"
    page = Chunk("finance/a.md#000", "finance/a.md", "finance", "expense form")
    with closing(ChunkStore(str(path))) as store:
        store.replace_document("finance/a.md", [page], checksum="c")
    return path


def columns(path):
    with closing(sqlite3.connect(path)) as connection:
        return {
            table: [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
            for table in ("chunks", "documents")
        }


# ---------- Reading the setting ----------


# Empty counts as unset, as for API_DOCS: a container often passes on a setting without a value.
@pytest.mark.parametrize("value", [None, "", "0"])
def test_it_is_off_unless_switched_on(monkeypatch, made, value):
    if value is not None:
        monkeypatch.setenv(ENABLED, value)
    monkeypatch.setenv(FOLDER, "a folder that is not used")

    assert embedding_model() is None
    assert made == []


def test_one_switches_it_on_with_the_model_from_the_folder(monkeypatch, made, tmp_path):
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv(FOLDER, str(tmp_path))

    assert isinstance(embedding_model(), FakeModel)
    assert made == [tmp_path]


@pytest.mark.parametrize("value", ["true", "yes", "on", "2", "01", " 1", "zebra"])
def test_any_other_value_is_an_error(monkeypatch, made, value):
    # Whoever wrote "true" wants it on. Taking that for "off" would hide the mistake.
    monkeypatch.setenv(ENABLED, value)

    with pytest.raises(EmbeddingModelError) as caught:
        embedding_model()

    assert ENABLED in str(caught.value) and "zebra" not in str(caught.value)
    assert made == []


@pytest.mark.parametrize("folder", [None, "", "  "])
def test_on_without_a_folder_is_an_error(monkeypatch, made, folder):
    # An empty path would mean the folder in which the program was started.
    monkeypatch.setenv(ENABLED, "1")
    if folder is not None:
        monkeypatch.setenv(FOLDER, folder)

    with pytest.raises(EmbeddingModelError, match=FOLDER):
        embedding_model()

    assert made == []


# ---------- Starting the service ----------


def test_a_wrong_value_stops_the_start(database, monkeypatch):
    monkeypatch.setenv(ENABLED, "zebra")

    message = refusal(create_app(db_path=str(database)))

    assert ENABLED in message and "zebra" not in message


def test_a_missing_model_stops_the_start(database, monkeypatch, tmp_path):
    # Going on with the word search alone would hide that the better search is not there.
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv(FOLDER, str(tmp_path / "zebra"))

    message = refusal(create_app(db_path=str(database)))

    assert FOLDER in message and "zebra" not in message


def test_an_error_of_the_model_s_packages_is_not_quoted(database, monkeypatch, tmp_path):
    def broken(_folder):
        raise RuntimeError("cannot load /zebra/model")

    monkeypatch.setattr(embeddings, "EmbeddingModel", broken)
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv(FOLDER, str(tmp_path))

    message = refusal(create_app(db_path=str(database)))

    assert "embedding model" in message and "RuntimeError" in message
    assert "zebra" not in message


def test_the_model_is_loaded_at_the_start_and_not_when_the_app_is_made(
    database, monkeypatch, made, tmp_path
):
    # The app is made when its file is imported, which tests and tools do as well.
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv(FOLDER, str(tmp_path))

    create_app(db_path=str(database))

    assert made == []


def test_a_supplied_corpus_cannot_be_searched_by_meaning(monkeypatch, made, tmp_path):
    # It has no vectors, and the word search alone would not be what the setting promises.
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv(FOLDER, str(tmp_path))
    page = Chunk("company/a.md#000", "company/a.md", "general", "holiday form")

    message = refusal(create_app(chunks=[page], client_factory=NoAnswer))

    assert ENABLED in message


# ---------- Off equals today ----------


@pytest.mark.parametrize("value", [None, "0"])
def test_off_serves_the_word_search_from_an_unchanged_database(database, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(ENABLED, value)
    before = database.read_bytes()

    with TestClient(create_app(db_path=str(database), client_factory=NoAnswer)) as client:
        assert client.get("/health").json() == {"status": "ok"}

    assert database.read_bytes() == before
    assert type(LiveIndex(database).get()[0]) is BM25Index


def test_off_ignores_vectors_that_an_earlier_run_stored(database):
    # Someone tried it and switched it off again. Outdated vectors must not stop the start.
    with closing(ChunkStore(str(database), vectors=True)) as store:
        pages = [PageVectors("finance/a.md", "c", {"finance/a.md#000": OLD})]
        store.save_vectors(pages, "an old model")
        chunks = store.get_chunks(KNOWN_DEPARTMENTS)

    with TestClient(create_app(db_path=str(database), client_factory=NoAnswer)) as client:
        assert client.get("/health").status_code == 200
    index, _ = LiveIndex(database).get()

    asked = ("expense", KNOWN_DEPARTMENTS, 10)
    assert index.search(*asked) == BM25Index(chunks).search(*asked) != []


def test_off_loads_none_of_the_packages(database):
    # In a program of its own, because other tests here may have loaded them already.
    program = f"""
        import sys
        from fastapi.testclient import TestClient
        from src.api.app import create_app
        with TestClient(create_app()) as client:
            assert client.get("/health").status_code == 200
        print([name for name in {PACKAGES!r} if name in sys.modules])
    """
    settings = {**os.environ, **WORKING, "CHUNK_DB_PATH": str(database)}

    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(program)],
        cwd=ROOT, env=settings, capture_output=True, text=True, timeout=60,
    )

    assert (done.returncode, done.stdout.strip()) == (0, "[]"), done.stderr


# ---------- The commands ----------


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    pages = Corpus(tmp_path)
    pages.write()
    monkeypatch.setattr(cli, "MANIFEST_PATH", tmp_path / "manifest.csv")
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path / "data")
    return pages


def test_ingest_makes_the_vectors_when_it_is_on(corpus, monkeypatch, made, tmp_path, capsys):
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv(FOLDER, str(tmp_path))

    assert cli.main(["ingest", "--db", corpus.database]) == 0

    with closing(ChunkStore(corpus.database, vectors=True)) as store:
        assert store.pages_without_vectors(FakeModel().version) == []
    # The first run can take many minutes, so it says what it did.
    assert f"vectors made for {len(corpus.pages)} documents" in capsys.readouterr().out


def test_ingest_adds_nothing_to_the_database_when_it_is_off(corpus, capsys):
    assert cli.main(["ingest", "--db", corpus.database]) == 0

    assert "vector" not in columns(corpus.database)["chunks"]
    assert "vector_version" not in columns(corpus.database)["documents"]
    assert "vector" not in capsys.readouterr().out


@pytest.mark.parametrize("wrong", [{ENABLED: "zebra"}, {ENABLED: "1", FOLDER: "zebra"}])
@pytest.mark.parametrize("exists", [False, True])
def test_ingest_checks_the_setting_before_it_touches_the_database(
    corpus, monkeypatch, capsys, wrong, exists
):
    database = Path(corpus.database)
    if exists:
        assert cli.main(["ingest", "--db", corpus.database]) == 0
    before = database.read_bytes() if exists else None
    # With a change to load, so an unchanged database is not just a run without work.
    first = next(iter(corpus.pages))
    corpus.pages[first] += "\nMore words.\n"
    corpus.write()
    capsys.readouterr()
    for name, value in wrong.items():
        monkeypatch.setenv(name, value)

    assert cli.main(["ingest", "--db", corpus.database]) == 1

    error = capsys.readouterr().err
    assert list(wrong)[-1] in error and "zebra" not in error
    # Whoever withdrew a page must learn that this run did not take it away.
    assert "nothing was changed" in error and "withdrawn" in error and "still served" in error
    assert (database.read_bytes() if database.exists() else None) == before


def test_ingest_reports_a_model_that_fails_and_keeps_the_pages(
    corpus, monkeypatch, tmp_path, capsys
):
    def fail(_text):
        raise RuntimeError("zebra: cannot allocate memory")

    monkeypatch.setattr(embeddings, "EmbeddingModel", lambda _folder: FakeModel(before=fail))
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv(FOLDER, str(tmp_path))

    assert cli.main(["ingest", "--db", corpus.database]) == 1

    shown = capsys.readouterr()
    assert shown.out == ""
    assert "RuntimeError" in shown.err and "zebra" not in shown.err
    # The texts were loaded before the model was asked, so the next run only makes the vectors.
    with closing(ChunkStore(corpus.database)) as store:
        assert store.document_ids() == set(corpus.pages)


@pytest.mark.parametrize("wrong", [{ENABLED: "zebra"}, {ENABLED: "1", FOLDER: "zebra"}])
def test_ask_stops_when_the_setting_is_wrong(database, monkeypatch, capsys, wrong):
    for name, value in wrong.items():
        monkeypatch.setenv(name, value)

    code = cli.main(["ask", "--role", "finance", "--db", str(database), "expense"])

    shown = capsys.readouterr()
    assert code != 0 and shown.out == ""
    assert list(wrong)[-1] in shown.err and "zebra" not in shown.err


# ---------- Reading chunks and vectors together ----------


def fill(path, pages, version="fake:1"):
    """Store pages with vectors: document ID -> (department, text, vector)."""
    with closing(ChunkStore(str(path), vectors=True)) as store:
        for document_id, (department, text, numbers) in pages.items():
            page = Chunk(f"{document_id}#000", document_id, department, text)
            store.replace_document(document_id, [page], checksum="c")
            store.save_vectors([PageVectors(document_id, "c", {page.chunk_id: numbers})], version)


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_chunks_and_vectors_come_from_the_same_moment(tmp_path, journal):
    path = tmp_path / "chunks.db"
    fill(path, {"company/a.md": ("general", "old words", OLD)})
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(f"PRAGMA journal_mode={journal}")
    selects = []

    def write_in_between(statement):
        # Called at the start of each statement. ingest changes the page after the first read.
        if "SELECT" not in statement.upper():
            return
        selects.append(statement)
        if len(selects) != 2:
            return
        with closing(sqlite3.connect(path, timeout=0)) as other:
            try:
                with other:
                    other.execute(
                        "UPDATE chunks SET text = 'new words', vector = ?", (NEW.tobytes(),)
                    )
            except sqlite3.OperationalError:
                pass  # Locked until the reader has finished, which is just as good.

    with closing(ChunkStore(str(path), must_exist=True)) as store:
        store._connection.set_trace_callback(write_in_between)
        chunks, vectors = store.get_chunks_and_vectors(KNOWN_DEPARTMENTS, "fake:1")

    read = (chunks[0].text, vectors["company/a.md#000"])
    assert read in [("old words", OLD), ("new words", NEW)]


def test_the_database_is_free_again_after_reading(tmp_path):
    # A read that is never ended would stop every later ingest.
    path = tmp_path / "chunks.db"
    fill(path, {"company/a.md": ("general", "words", OLD)})

    with closing(ChunkStore(str(path), must_exist=True)) as reader:
        reader.get_chunks_and_vectors(KNOWN_DEPARTMENTS, "fake:1")
        with closing(sqlite3.connect(path, timeout=0)) as other, other:
            other.execute("UPDATE chunks SET text = 'new words'")
        chunks, _ = reader.get_chunks_and_vectors(KNOWN_DEPARTMENTS, "fake:1")

    assert chunks[0].text == "new words"


def test_reading_both_returns_the_departments_asked_for_and_current_vectors(tmp_path):
    path = tmp_path / "chunks.db"
    fill(path, {
        "company/a.md": ("general", "leave", OLD),
        "finance/b.md": ("finance", "salaries", NEW),
    })
    fill(path, {"company/c.md": ("general", "travel", NEW)}, version="an old model")

    with closing(ChunkStore(str(path), must_exist=True)) as store:
        chunks, vectors = store.get_chunks_and_vectors(frozenset({"general"}), "fake:1")
        nothing = store.get_chunks_and_vectors(frozenset(), "fake:1")
        with pytest.raises(ValueError, match="legal"):
            store.get_chunks_and_vectors(frozenset({"general", "legal"}), "fake:1")

    assert [chunk.chunk_id for chunk in chunks] == ["company/a.md#000", "company/c.md#000"]
    assert vectors == {"company/a.md#000": OLD}
    assert nothing == ([], {})


def test_a_database_from_before_the_setting_has_chunks_but_no_vectors(database):
    with closing(ChunkStore(str(database), must_exist=True)) as store:
        chunks, vectors = store.get_chunks_and_vectors(KNOWN_DEPARTMENTS, "fake:1")

    assert [chunk.chunk_id for chunk in chunks] == ["finance/a.md#000"]
    assert vectors == {}
    assert "vector" not in columns(database)["chunks"]  # A reader never changes the database.
