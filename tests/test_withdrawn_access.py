"""Access that was taken away must be gone, even when something else goes wrong.

FR-05, FR-14 and FR-15. The other files test each step when all goes well. Here a page fails, the
stored labels are damaged, or the database is in a mode that hides changes.
"""

import os
import sqlite3
import time
from contextlib import closing

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.core.config import allowed_departments
from src.generation.answer import Completion
from src.ingestion.ingest import ingest
from src.retrieval import live_index
from src.retrieval.live_index import MAX_STALE, RETRY_PAUSE, LiveIndex
from tests.replies import model_reply
from tests.test_ingest_removal import write_corpus
from tests.test_live_index import Clock, ids, put, remove

# In the order the manifest lists them, so the page that fails comes before the restricted one.
PAGES = [("company/a.md", "general"), ("company/b.md", "general"), ("finance/z.md", "finance")]
SECRET = "finance/z.md"


@pytest.fixture
def database(tmp_path):
    return tmp_path / "chunks.db"


@pytest.fixture
def corpus(tmp_path, database):
    """Three pages that were ingested without a problem."""
    corpus = write_corpus(tmp_path, PAGES)
    run(corpus, database)
    return corpus


def run(corpus, database, **options):
    with closing(ChunkStore(str(database))) as store:
        return ingest(*corpus, store, **options)


def change(database, statement, *values):
    """Change the file as something other than our own code would."""
    with closing(sqlite3.connect(database)) as connection, connection:
        assert connection.execute(statement, values).rowcount > 0


def readable(database, role):
    with closing(ChunkStore(str(database))) as store:
        return {chunk.document_id for chunk in store.get_chunks(allowed_departments(role))}


def used_to_be_general(database):
    """As if the page was ingested before a rule made it a finance page."""
    change(database, "UPDATE chunks SET department = 'general' WHERE document_id = ?", SECRET)
    change(database, "UPDATE documents SET department = 'general' WHERE document_id = ?", SECRET)
    assert SECRET in readable(database, "new_hire")


# --- a page that became more restricted ---


BROKEN = {
    "changed": lambda page: page.write_text("not what the manifest lists", encoding="utf-8"),
    "missing": lambda page: page.unlink(),
}


@pytest.mark.parametrize("breaking", BROKEN.values(), ids=BROKEN)
def test_a_restricted_page_is_withdrawn_even_if_an_earlier_page_fails(
    corpus, database, breaking
):
    used_to_be_general(database)
    breaking(corpus[1] / "general" / "company" / "a.md")

    with pytest.raises((ValueError, OSError)):
        run(corpus, database)

    assert SECRET not in readable(database, "new_hire")
    # Only the restricted page is touched: the others keep answering.
    assert readable(database, "new_hire") == {"company/a.md", "company/b.md"}


def test_a_restricted_page_is_withdrawn_even_if_it_fails_itself(corpus, database):
    used_to_be_general(database)
    (corpus[1] / "finance" / SECRET).unlink()

    with pytest.raises(OSError):
        run(corpus, database)

    assert SECRET not in readable(database, "new_hire")


def test_a_restricted_page_comes_back_for_its_new_readers(corpus, database):
    used_to_be_general(database)

    report = run(corpus, database)

    assert SECRET not in readable(database, "new_hire")
    assert SECRET in readable(database, "finance")
    # It was loaded again. "Removed" is for pages that left the manifest.
    assert (report.loaded, report.removed) == (1, 0)


def test_changing_the_department_of_many_pages_is_not_a_removal(corpus, database):
    # The limit on removals protects against a cut-off manifest. These pages are all listed,
    # and a limit here would leave them open to their old readers.
    change(database, "UPDATE chunks SET department = 'people'")
    change(database, "UPDATE documents SET department = 'people'")

    report = run(corpus, database, max_removed_share=0)

    assert report.loaded == len(PAGES)
    assert readable(database, "new_hire") == {"company/a.md", "company/b.md"}


def test_a_manifest_that_is_refused_withdraws_nothing(corpus, database):
    used_to_be_general(database)
    manifest = corpus[0]
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("company/a.md,general", "company/a.md,finance"),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="belongs to"):
        run(corpus, database)

    # A wrong manifest cannot be trusted to say what should go either.
    assert SECRET in readable(database, "new_hire")


# --- a database that was damaged or edited ---


def test_a_chunk_with_a_wrong_label_is_repaired_by_the_next_run(corpus, database):
    # The page's own record still says finance, so the page looks unchanged.
    change(database, "UPDATE chunks SET department = 'general' WHERE document_id = ?", SECRET)

    run(corpus, database)

    assert SECRET not in readable(database, "new_hire")
    assert SECRET in readable(database, "finance")


def test_one_wrong_label_among_many_is_enough(corpus, database):
    change(
        database,
        "INSERT INTO chunks (chunk_id, document_id, department, text) VALUES (?, ?, ?, ?)",
        f"{SECRET}#001", SECRET, "general", "the second half of the page",
    )

    run(corpus, database)

    assert SECRET not in readable(database, "new_hire")
    assert SECRET in readable(database, "finance")


def test_a_chunk_with_a_wrong_label_is_withdrawn_even_if_an_earlier_page_fails(corpus, database):
    change(database, "UPDATE chunks SET department = 'general' WHERE document_id = ?", SECRET)
    BROKEN["changed"](corpus[1] / "general" / "company" / "a.md")

    with pytest.raises(ValueError):
        run(corpus, database)

    assert SECRET not in readable(database, "new_hire")


def test_a_page_that_lost_its_chunks_is_loaded_again(corpus, database):
    # Otherwise the run reports success and the page can never be found.
    change(database, "DELETE FROM chunks WHERE document_id = 'company/a.md'")

    report = run(corpus, database)

    assert (report.loaded, report.unchanged) == (1, 2)
    assert "company/a.md" in readable(database, "new_hire")


def test_pages_that_are_in_order_are_not_loaded_again(corpus, database):
    report = run(corpus, database)

    assert (report.loaded, report.unchanged, report.removed) == (0, 3, 0)


# --- a database in WAL mode ---
#
# We never choose this mode, but the setting is stored in the file, and a backup program or an
# administrator can choose it. Changes then go to a second file, "chunks.db-wal", and the
# database file itself stays as it was for as long as any program has it open.


def make_old(*paths):
    past = time.time() - 3600
    for path in paths:
        os.utime(path, (past, past))


@pytest.fixture
def wal(database):
    put(database, "company/a.md", "holiday policy")
    put(database, "company/b.md", "travel policy")
    # Stays open, as a backup program does. Closing the last connection would end the mode's
    # effect, because SQLite then copies everything back into the database file.
    with closing(sqlite3.connect(database)) as other:
        assert other.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        other.execute("SELECT COUNT(*) FROM chunks").fetchone()
        yield other


def side_file(database):
    return database.with_name(database.name + "-wal")


def test_a_deleted_page_disappears_in_wal_mode(database, wal):
    make_old(database)
    clock = Clock()
    live = LiveIndex(database, clock=clock)
    assert ids(live) == {"company/a.md#000", "company/b.md#000"}
    before = os.stat(database)

    remove(database, "company/b.md")
    after = os.stat(database)
    # Shows that this really is the case where the database file gives nothing away.
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    clock.now += MAX_STALE

    assert ids(live) == {"company/a.md#000"}


def test_a_deleted_page_disappears_when_the_side_file_is_written_from_the_start(database, wal):
    # After SQLite has copied the changes back, it reuses the side file. Its size then stays the
    # same, so looking at the size alone would miss this.
    put(database, "company/c.md", "parking policy")
    wal.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
    make_old(database, side_file(database))
    clock = Clock()
    live = LiveIndex(database, clock=clock)
    assert "company/b.md#000" in ids(live)
    size = side_file(database).stat().st_size

    remove(database, "company/b.md")
    assert side_file(database).stat().st_size == size
    clock.now += MAX_STALE

    assert ids(live) == {"company/a.md#000", "company/c.md#000"}


def test_a_database_in_wal_mode_is_not_loaded_again_and_again(database, wal, monkeypatch):
    put(database, "company/c.md", "parking policy")
    make_old(database, side_file(database))
    loads = []
    real = live_index.BM25Index
    monkeypatch.setattr(live_index, "BM25Index", lambda chunks: loads.append(1) or real(chunks))
    clock = Clock()
    live = LiveIndex(database, clock=clock)

    for _ in range(4):
        live.get()
        clock.now += RETRY_PAUSE
        time.sleep(0.1)  # Time for a load in the background, if one was started.

    assert len(loads) == 1


# --- the command line ---


class Model:
    def __init__(self):
        self.prompts = []

    def generate(self, prompt):
        self.prompts.append(prompt)
        return Completion(model_reply("company/a.md#000", answer="Yes."))


@pytest.mark.parametrize("role", ["new_hire", "finance"])
@pytest.mark.parametrize("options", [[], ["--answer"]], ids=["search", "answer"])
def test_the_command_line_hides_the_pages_that_the_service_hides(
    database, capsys, role, options
):
    put(database, "company/a.md", "holiday policy")
    put(database, SECRET, "holiday bonus for directors", department="general")
    model = Model()

    code = cli.main(
        ["ask", "--role", role, "--db", str(database), *options, "holiday"],
        client_factory=lambda: model,
    )

    shown = capsys.readouterr()
    assert code == 0
    assert "company/a.md#000" in shown.out
    assert not any("bonus" in text or SECRET in text for text in [shown.out, *model.prompts])
    # A person using the command can repair it, so they are told that a page is hidden.
    assert "1 document" in shown.err and "ingest" in shown.err
    assert SECRET not in shown.err


def test_the_command_line_says_nothing_extra_when_all_is_well(database, capsys):
    put(database, "company/a.md", "holiday policy")

    assert cli.main(["ask", "--role", "new_hire", "--db", str(database), "holiday"]) == 0

    assert capsys.readouterr().err == ""
