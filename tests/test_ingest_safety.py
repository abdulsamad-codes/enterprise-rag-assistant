"""Two ingest runs at the same time, and a database that never got a document.

The newest run read the newest manifest, so it wins (FR-14). An older run that is still working
must stop before it writes again. It could otherwise bring back a page that was just withdrawn.
"""

import hashlib
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from threading import Event, Thread

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion import ingest as ingest_module
from src.ingestion.ingest import ingest

A, B, SECRET = "company/a.md", "company/b.md", "company/secret.md"
TEXTS = {A: "alpha words", B: "beta words", SECRET: "secret words"}
ROOT = Path(__file__).resolve().parents[1]


class Project:
    def __init__(self, root):
        self.root = root
        self.manifest = root / cli.MANIFEST_PATH
        self.database = root / "chunks.db"

    def list_pages(self, pages):
        """Write the pages and a manifest that lists only them, as an administrator would."""
        rows = ["source_path,department,sha256"]
        for source, text in pages.items():
            page = self.root / "data" / "general" / source
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_bytes(text.encode())
            rows.append(f"{source},general,{hashlib.sha256(text.encode()).hexdigest()}")
        self.manifest.parent.mkdir(exist_ok=True)
        self.manifest.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def ingest(self):
        with closing(ChunkStore(str(self.database))) as store:
            # Removing one page of three is over the normal limit, which is not tested here.
            return ingest(self.manifest, self.root / "data", store, max_removed_share=1)

    def stored(self):
        with closing(ChunkStore(str(self.database), must_exist=True)) as store:
            return {chunk.document_id: chunk.text for chunk in store.get_chunks(KNOWN_DEPARTMENTS)}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return Project(tmp_path)


# Both are called after a run has read its manifest: the first before it removes anything, the
# second while it reads the pages, when its removals are done.
MOMENTS = {"before it removes pages": "department_for", "while it reads pages": "page_sha256"}


@pytest.fixture(params=MOMENTS.values(), ids=MOMENTS)
def during(request, monkeypatch):
    """Do something once in the middle of the next run, as another program would."""

    def arrange(action):
        original = getattr(ingest_module, request.param)
        waiting = [action]

        def interrupted(*args):
            if waiting:
                waiting.pop()()
            return original(*args)

        monkeypatch.setattr(ingest_module, request.param, interrupted)

    return arrange


def _newer_run(project, pages, reports=None):
    def run():
        project.list_pages(pages)
        report = project.ingest()
        if reports is not None:
            reports.append(report)

    return run


# --- BUG-INGEST-010: the newest run wins ---


def test_an_older_run_cannot_bring_back_a_withdrawn_page(project, during):
    project.list_pages(TEXTS)
    project.ingest()
    remaining = {A: TEXTS[A], B: TEXTS[B]}
    during(_newer_run(project, remaining))

    with pytest.raises(ValueError, match="newer"):
        project.ingest()

    assert project.stored() == remaining


def test_an_older_run_cannot_add_a_page_that_the_newer_manifest_leaves_out(project, during):
    # The newer run has nothing to change here, so the pages alone cannot show that it ran.
    project.list_pages({A: TEXTS[A]})
    project.ingest()
    project.list_pages({A: TEXTS[A], SECRET: TEXTS[SECRET]})
    reports = []
    during(_newer_run(project, {A: TEXTS[A]}, reports))

    with pytest.raises(ValueError, match="newer"):
        project.ingest()

    assert (reports[0].loaded, reports[0].removed) == (0, 0)
    assert project.stored() == {A: TEXTS[A]}


def test_an_older_run_cannot_remove_a_page_that_the_newer_run_added(project, during):
    project.list_pages({A: TEXTS[A]})
    project.ingest()
    during(_newer_run(project, {A: TEXTS[A], B: TEXTS[B]}))

    # The first moment is before the older run asks which pages are stored.
    project.list_pages({A: "alpha, edited"})
    with pytest.raises(ValueError, match="newer"):
        project.ingest()

    assert project.stored() == {A: TEXTS[A], B: TEXTS[B]}


def test_the_newer_run_is_not_held_up(project, during):
    # It may be the one that withdraws a page, and that never waits for another run.
    project.list_pages(TEXTS)
    project.ingest()
    reports = []
    during(_newer_run(project, {A: TEXTS[A]}, reports))

    with pytest.raises(ValueError, match="newer"):
        project.ingest()

    assert reports[0].removed == 2


def test_the_command_says_why_the_older_run_stopped(project, during, capsys):
    project.list_pages(TEXTS)
    command = ["ingest", "--db", "chunks.db", "--max-removed-share", "1"]
    assert cli.main(command) == 0
    codes = []

    def newer_command():
        project.list_pages({A: TEXTS[A]})
        codes.append(cli.main(command))

    during(newer_command)
    capsys.readouterr()

    assert (cli.main(command), codes) == (1, [0])
    error = capsys.readouterr().err
    assert error.startswith("error: ") and error.count("\n") == 1
    assert "newer" in error and "ingest" in error
    # Page names are not needed to understand it.
    assert "company/" not in error


def test_an_older_first_run_does_not_delete_the_database_of_the_newer_one(project, monkeypatch):
    # A failed first run deletes its empty database. Here the newer run is still reading its
    # pages, so nothing is stored yet, but the file is in use.
    project.list_pages({A: TEXTS[A]})
    original, unlink = ingest_module.page_sha256, Path.unlink
    started, go_on = Event(), Event()
    codes, deleted = [], []
    newer = Thread(target=lambda: codes.append(cli.main(["ingest", "--db", "chunks.db"])))

    def wait_in_both_runs(*args):
        if not started.is_set():
            if newer.ident is None:  # The older run gets here first, and starts the newer one.
                newer.start()
                assert started.wait(30)
            else:
                started.set()
                assert go_on.wait(30)
        return original(*args)

    def record(path, *args, **kwargs):  # Windows refuses to delete it, so the attempt counts.
        deleted.append(path.name)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(ingest_module, "page_sha256", wait_in_both_runs)
    monkeypatch.setattr(Path, "unlink", record)
    try:
        assert cli.main(["ingest", "--db", "chunks.db"]) == 1
    finally:
        go_on.set()
        newer.join(30)

    assert (codes, deleted) == ([0], [])
    assert project.stored() == {A: TEXTS[A]}


def test_no_moment_lets_a_withdrawn_page_come_back(project, monkeypatch):
    # The newer run comes at each statement of the older one in turn, also between the moment
    # it checks and the moment it writes. If the database is locked just then, the newer run
    # fails with an error, and whoever started it knows.
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kw: connect(*args, **{**kw, "timeout": 0}))
    finished, moment = 0, 0
    while True:
        project.database.unlink(missing_ok=True)
        project.list_pages({A: TEXTS[A]})
        project.ingest()
        project.list_pages({A: TEXTS[A], SECRET: TEXTS[SECRET]})
        seen, succeeded = [], []

        def step(statement):
            seen.append(statement)
            if len(seen) == moment + 1:
                project.list_pages({A: TEXTS[A]})
                try:
                    project.ingest()
                    succeeded.append(True)
                except sqlite3.OperationalError:
                    pass

        with closing(ChunkStore(str(project.database))) as older:
            older._connection.set_trace_callback(step)
            try:
                ingest(project.manifest, project.root / "data", older, max_removed_share=1)
            except (ValueError, sqlite3.OperationalError):
                pass
        if len(seen) <= moment:
            break
        # After the older run saved its pages, the newer one removes the page again.
        if succeeded:
            finished += 1
            assert project.stored() == {A: TEXTS[A]}, f"after {seen[moment]!r}"
        moment += 1

    assert finished >= 5  # Otherwise this proved nothing.


def test_an_older_run_cannot_remove_a_page_whose_label_the_newer_run_corrected(project, monkeypatch):
    project.list_pages({A: TEXTS[A]})
    with closing(ChunkStore(str(project.database))) as store:
        wrong = ingest_module.chunk_document(A, "finance", TEXTS[A])
        store.replace_document(A, wrong, checksum="1")
    stored_labels, waiting = ChunkStore.stored_labels, [project.ingest]

    def then_corrected(store):
        labels = stored_labels(store)
        if waiting:
            waiting.pop()()
        return labels

    monkeypatch.setattr(ChunkStore, "stored_labels", then_corrected)

    with pytest.raises(ValueError, match="newer"):
        project.ingest()

    assert project.stored() == {A: TEXTS[A]}


def test_two_runs_never_get_the_same_number(project, monkeypatch):
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kw: connect(*args, **{**kw, "timeout": 0}))
    with closing(ChunkStore("chunks.db")) as first, closing(ChunkStore("chunks.db")) as second:
        others = []

        def start_another(_statement):
            try:
                others.append(second.start_run())
            except sqlite3.OperationalError:
                pass  # Locked: it gets no number at all, and its run fails.

        first._connection.set_trace_callback(start_another)
        try:
            others.append(first.start_run())
        except sqlite3.OperationalError:
            pass
        first._connection.set_trace_callback(None)
        others.append(first.start_run())

    assert len(others) >= 2 and len(set(others)) == len(others)


def test_runs_after_each_other_all_work(project):
    project.list_pages(TEXTS)
    assert project.ingest().loaded == 3
    assert project.ingest().unchanged == 3
    # Also after a run that was stopped: nothing may be left that keeps the next one out.
    (project.root / "data" / "general" / A).unlink()
    with pytest.raises(OSError):
        project.ingest()
    project.list_pages({A: "alpha, edited", B: TEXTS[B]})
    assert project.ingest().loaded == 1
    assert project.stored() == {A: "alpha, edited", B: TEXTS[B]}


# --- BUG-CLI-005: a database without documents is not an answer ---

EMPTY = "error: chunks.db holds no documents; run the ingest command first\n"


def _ask(role="hr"):
    return cli.main(["ask", "--role", role, "--db", "chunks.db", "alpha"])


def test_ask_says_that_an_empty_database_holds_no_documents(project, capsys):
    ChunkStore("chunks.db").close()

    assert _ask() == 1

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", EMPTY)


def test_a_first_run_that_was_killed_does_not_look_like_a_missing_answer(project, capsys):
    # Killed by the system, so no cleaning up can happen, unlike after Ctrl+C.
    project.list_pages(TEXTS)
    script = (
        "import os; from src import cli; from src.ingestion import ingest\n"
        "ingest.page_sha256 = lambda *args: os._exit(9)\n"
        "cli.main(['ingest', '--db', 'chunks.db'])"
    )
    killed = subprocess.run(
        [sys.executable, "-c", script], env=os.environ | {"PYTHONPATH": str(ROOT)}, timeout=60
    )
    assert killed.returncode == 9

    assert _ask() == 1

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", EMPTY)


def test_a_page_that_the_role_may_not_read_is_still_only_not_found(project, capsys):
    # The new message may only speak of the whole database, or it would tell an engineer that
    # documents exist which they may not read (design rule 4).
    with closing(ChunkStore("chunks.db")) as store:
        path = "finance/expenses.md"
        chunk = ingest_module.chunk_document(path, "finance", "# Expenses\nalpha words\n")
        store.replace_document(path, chunk, checksum="1")

    assert _ask("engineer") == 0

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("not found\n", "")


def test_pages_with_outdated_labels_are_not_called_an_empty_database(project, capsys):
    # They are there, and only another ingest brings them back. The warning says so.
    with closing(ChunkStore("chunks.db")) as store:
        chunk = ingest_module.chunk_document(A, "finance", TEXTS[A])
        store.replace_document(A, chunk, checksum="1")

    assert _ask() == 0

    captured = capsys.readouterr()
    assert captured.out == "not found\n"
    assert captured.err.startswith("warning: ") and "holds no documents" not in captured.err
