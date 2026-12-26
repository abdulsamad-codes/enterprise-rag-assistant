"""A failed ingestion leaves the previous documents in service (FR-24).

One thing is not put back: access that was taken away. A page that left the manifest, or moved to
another department, is withdrawn first and stays withdrawn (FR-14).
"""

import hashlib
import sqlite3
from contextlib import closing

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion import ingest as ingest_module
from src.ingestion.ingest import ingest

A, B, C, NEW = "company/a.md", "company/b.md", "company/c.md", "company/d.md"
# Removing one page of three is over the normal limit, which is not what these tests are about.
ANY_REMOVAL = {"max_removed_share": 1}


class Corpus:
    """A manifest with its pages, and the database they are loaded into."""

    def __init__(self, root):
        self.manifest = root / "manifest.csv"
        self.data = root / "data"
        self.database = root / "chunks.db"

    def page(self, source):
        return self.data / "general" / source

    def write(self, pages):
        rows = ["source_path,department,sha256"]
        for source, text in pages.items():
            self.page(source).parent.mkdir(parents=True, exist_ok=True)
            self.page(source).write_bytes(text.encode())
            rows.append(f"{source},general,{hashlib.sha256(text.encode()).hexdigest()}")
        self.manifest.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def run(self, watch=None):
        with closing(ChunkStore(str(self.database))) as store:
            if watch:
                store._connection.set_trace_callback(lambda _statement: watch())
            return ingest(self.manifest, self.data, store, **ANY_REMOVAL)

    def served(self):
        """What another program, such as the running service, reads at this moment."""
        with closing(sqlite3.connect(self.database, timeout=0)) as connection:
            return dict(connection.execute("SELECT document_id, text FROM chunks"))

    def change(self, statement):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(statement)


OLD = {A: "a, old", B: "b, old", C: "c, old"}
EDITED = {A: "a, edited", B: "b, edited", C: "c, edited", NEW: "d, new"}


@pytest.fixture
def corpus(tmp_path):
    corpus = Corpus(tmp_path)
    corpus.write(OLD)
    corpus.run()
    assert corpus.served() == OLD
    return corpus


# --- a page that cannot be loaded ---


BROKEN = {
    "missing": lambda page: page.unlink(),
    "not what the manifest lists": lambda page: page.write_bytes(b"something else"),
}


@pytest.mark.parametrize("breaking", BROKEN.values(), ids=BROKEN)
@pytest.mark.parametrize("broken", [B, NEW])
def test_a_bad_page_leaves_every_old_page_in_service(corpus, breaking, broken):
    corpus.write(EDITED)
    breaking(corpus.page(broken))

    with pytest.raises((ValueError, OSError)):
        corpus.run()

    assert corpus.served() == OLD


def test_a_page_that_is_not_text_leaves_every_old_page_in_service(corpus):
    corpus.write(EDITED)
    # The checksum fits, so only reading the text shows the problem.
    bad = b"\xff\xfe\xfa"
    corpus.page(C).write_bytes(bad)
    listed = corpus.manifest.read_text(encoding="utf-8")
    good_sum = hashlib.sha256(EDITED[C].encode()).hexdigest()
    corpus.manifest.write_text(
        listed.replace(good_sum, hashlib.sha256(bad).hexdigest()), encoding="utf-8"
    )

    with pytest.raises(UnicodeDecodeError):
        corpus.run()

    assert corpus.served() == OLD


def test_a_page_that_became_empty_keeps_its_old_text_if_the_run_fails(corpus):
    corpus.write({**EDITED, A: ""})
    corpus.page(C).unlink()

    with pytest.raises(OSError):
        corpus.run()

    assert corpus.served() == OLD


def test_the_first_run_stores_nothing_if_it_fails(tmp_path):
    corpus = Corpus(tmp_path)
    corpus.write(OLD)
    corpus.page(C).unlink()

    with pytest.raises(OSError):
        corpus.run()

    assert corpus.served() == {}


# --- a run that is stopped, or a database that fails ---


@pytest.mark.parametrize("stop", [KeyboardInterrupt, MemoryError])
def test_a_stopped_run_leaves_every_old_page_in_service(corpus, monkeypatch, stop):
    corpus.write(EDITED)
    chunk_document = ingest_module.chunk_document

    def stop_at_c(source, department, text):
        if source == C:
            raise stop
        return chunk_document(source, department, text)

    monkeypatch.setattr(ingest_module, "chunk_document", stop_at_c)

    with pytest.raises(stop):
        corpus.run()

    assert corpus.served() == OLD


@pytest.mark.parametrize("failing", [A, C, NEW])
def test_a_database_that_fails_while_writing_keeps_every_old_page(corpus, failing):
    corpus.write(EDITED)
    # Stands in for a full disk at this page.
    corpus.change(
        f"CREATE TRIGGER full BEFORE INSERT ON chunks WHEN NEW.document_id = '{failing}' "
        "BEGIN SELECT RAISE(ABORT, 'full'); END"
    )

    with pytest.raises(sqlite3.Error):
        corpus.run()

    assert corpus.served() == OLD


# --- access that was taken away does not come back ---


def test_a_failed_run_still_withdraws_a_page_that_left_the_manifest(corpus):
    corpus.write({A: "a, edited", C: "c, edited"})
    corpus.page(C).unlink()

    with pytest.raises(OSError):
        corpus.run()

    # B is gone. The others keep the old text, not a mix.
    assert corpus.served() == {A: OLD[A], C: OLD[C]}


def test_a_failed_run_still_withdraws_a_page_from_its_old_department(corpus):
    corpus.change(f"UPDATE chunks SET department = 'people' WHERE document_id = '{B}'")
    corpus.write(EDITED)
    corpus.page(C).unlink()

    with pytest.raises(OSError):
        corpus.run()

    assert corpus.served() == {A: OLD[A], C: OLD[C]}


# --- a run that succeeds ---


def test_the_service_never_sees_a_mix_while_a_run_is_working(corpus):
    seen = []

    def watch():
        try:
            now = corpus.served()
        except sqlite3.OperationalError:
            return  # Locked: the service would wait, and see nothing half done.
        if now not in seen:
            seen.append(now)

    corpus.write(EDITED)
    corpus.run(watch)
    watch()

    assert seen == [OLD, EDITED]


def test_the_next_run_after_a_failure_loads_everything(corpus):
    corpus.write(EDITED)
    corpus.page(C).unlink()
    with pytest.raises(OSError):
        corpus.run()

    corpus.write({**EDITED, B: ""})
    report = corpus.run()

    assert corpus.served() == {A: EDITED[A], C: EDITED[C], NEW: EDITED[NEW]}
    assert (report.loaded, report.empty, report.unchanged) == (3, 1, 0)
    with closing(ChunkStore(str(corpus.database))) as store:
        # Each page keeps its own record, or the next run would do all the work again.
        assert store.document_ids() == {A, C, NEW}
        assert len(store.get_chunks(KNOWN_DEPARTMENTS)) == 3
    assert corpus.run().unchanged == 3


def test_a_document_is_found_without_searching_the_whole_table(corpus):
    # All changes are saved in one step, and the service waits for it. Measured with 18,000
    # chunks: 31 seconds without the index. A database from before gets it when it is opened.
    corpus.change("DROP INDEX chunks_by_document")
    corpus.run()

    with closing(sqlite3.connect(corpus.database)) as connection:
        plan = connection.execute(
            "EXPLAIN QUERY PLAN DELETE FROM chunks WHERE document_id = 'x'"
        ).fetchall()
    assert "USING INDEX" in plan[0][-1]


# --- the command ---


@pytest.mark.parametrize("stop", [KeyboardInterrupt, RuntimeError])
def test_a_stopped_first_run_leaves_no_empty_database(tmp_path, monkeypatch, stop):
    # "ask" would answer "not found" to everything from such a file.
    corpus = Corpus(tmp_path)
    corpus.write(OLD)
    monkeypatch.setattr(cli, "MANIFEST_PATH", corpus.manifest)
    monkeypatch.setattr(cli, "DATA_ROOT", corpus.data)

    def stopped(*_arguments, **_options):
        raise stop

    monkeypatch.setattr(cli, "ingest", stopped)

    with pytest.raises(stop):
        cli.main(["ingest", "--db", str(corpus.database)])

    assert not corpus.database.exists()
