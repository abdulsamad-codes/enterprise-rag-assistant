import hashlib
import io
import subprocess
import sys
from pathlib import Path

import pytest

from src import cli
from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk

FINANCE_TEXT = "Expense reimbursement: expense reimbursement uses the SECRET-LEDGER code."


def _chunk(source_path: str, department: str, title: str, text: str) -> Chunk:
    return Chunk(f"{source_path}#000", source_path, department, text, title)


def _make_db(path: Path, chunks: list[Chunk]) -> str:
    store = ChunkStore(str(path))
    for chunk in chunks:
        store.replace_document(chunk.document_id, [chunk])
    store.close()
    return str(path)


@pytest.fixture
def db(tmp_path):
    return _make_db(
        tmp_path / "chunks.db",
        [
            _chunk(
                "people-group/leave.md",
                "people",
                "Leave",
                "## Asking\n\nAsk your manager for leave.\n" + "filler " * 60 + "TAIL-END",
            ),
            # The strongest match for "expense reimbursement", and only finance may see it.
            _chunk("finance/expenses.md", "finance", "Expense Policy", FINANCE_TEXT),
            _chunk("company/support.md", "general", "Support", "Report a broken laptop."),
        ],
    )


def _ask(db: str, role: str, question: str, *extra: str) -> int:
    return cli.main(["ask", "--role", role, "--db", db, *extra, question])


def test_ask_prints_title_chunk_id_and_a_one_line_snippet(db, capsys):
    assert _ask(db, "hr", "manager leave") == 0

    lines = capsys.readouterr().out.splitlines()
    # Exactly two lines per hit: the heading line and one snippet line.
    assert len(lines) == 2
    assert lines[0] == "Leave — people-group/leave.md#000"
    assert lines[1].strip().startswith("## Asking Ask your manager for leave.")
    # A long chunk is cut short rather than dumped in full.
    assert "TAIL-END" not in lines[1]


def test_ask_as_hr_never_shows_a_finance_chunk(db, capsys):
    # "report" is in a general page, so hr gets a hit, but never the finance one.
    assert _ask(db, "hr", "expense report reimbursement") == 0

    captured = capsys.readouterr()
    everything = captured.out + captured.err
    assert "company/support.md#000" in captured.out
    for hidden in ("finance/expenses.md", "Expense Policy", "SECRET-LEDGER"):
        assert hidden not in everything


def test_ask_gives_the_same_reply_for_blocked_and_missing_content(db, capsys):
    assert _ask(db, "hr", "expense reimbursement") == 0
    blocked = capsys.readouterr()
    assert _ask(db, "hr", "zebra spaceship") == 0
    missing = capsys.readouterr()

    # Design rule 4: the reply must not reveal that a blocked page exists.
    assert blocked.out == missing.out == "not found\n"
    assert blocked.err == missing.err == ""


def test_ask_as_finance_does_see_the_finance_chunk(db, capsys):
    # Control for the tests above: the page is findable, so hiding it was the role's doing.
    assert _ask(db, "finance", "expense reimbursement") == 0

    assert "Expense Policy — finance/expenses.md#000" in capsys.readouterr().out


def test_ask_prints_at_most_k_results(db, capsys):
    assert _ask(db, "hr", "manager report", "--k", "1") == 0

    assert len(capsys.readouterr().out.splitlines()) == 2


def test_ask_with_an_unknown_role_exits_2_and_shows_nothing(db, capsys):
    assert _ask(db, "intern", "leave") == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Unknown role: 'intern'" in captured.err


@pytest.mark.parametrize("bad_k", ["0", "-1"])
def test_ask_with_k_below_one_exits_2_with_a_clean_error(db, capsys, bad_k):
    assert _ask(db, "hr", "leave", "--k", bad_k) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: --k must be at least 1, got {bad_k}\n"


def test_module_entry_point_returns_the_exit_code_without_a_traceback():
    # Runs the real command line. The bad --k is rejected before any database is opened.
    result = subprocess.run(
        [sys.executable, "-m", "src.cli", "ask", "--role", "hr", "--k", "0", "leave"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert "--k must be at least 1" in result.stderr
    assert "Traceback" not in result.stderr


def test_ask_without_a_database_exits_1_and_creates_nothing(tmp_path, capsys):
    missing = tmp_path / "nope.db"

    assert _ask(str(missing), "hr", "leave") == 1

    assert "ingest" in capsys.readouterr().err
    # SQLite would silently create an empty file, which would then answer "not found".
    assert not missing.exists()


def test_ask_does_not_crash_on_a_console_that_cannot_print_a_character(
    tmp_path, monkeypatch
):
    db = _make_db(
        tmp_path / "chunks.db",
        [_chunk("people-group/flow.md", "people", "Flow", "Leave request → manager ✅")],
    )
    # A Windows console or redirect using cp1252 has no arrow or check mark.
    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", console)

    assert _ask(db, "hr", "leave") == 0

    console.flush()
    assert b"people-group/flow.md#000" in raw.getvalue()


def test_ingest_command_loads_the_manifest_into_the_database(tmp_path, monkeypatch, capsys):
    # Pages live at data/<department>/<source_path>, and the source path must be one
    # ingest can map to a department: "people-group" is the real folder for "people".
    page = tmp_path / "data" / "people" / "people-group" / "leave.md"
    page.parent.mkdir(parents=True)
    page.write_text("Ask your manager for leave.\n", encoding="utf-8")
    checksum = hashlib.sha256(page.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    manifest = tmp_path / "manifest.csv"
    manifest.write_text(
        "source_path,department,sha256\n"
        f"people-group/leave.md,people,{checksum}\n",
        encoding="utf-8",
    )
    # Point the command at the tiny corpus so the test never touches the real data.
    monkeypatch.setattr(cli, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path / "data")
    db = str(tmp_path / "chunks.db")

    assert cli.main(["ingest", "--db", db]) == 0

    assert capsys.readouterr().out == (
        f"1 document checked: 1 loaded, 0 already up to date\n{db} holds 1 chunk\n"
    )
    store = ChunkStore(db)
    assert store.count() == 1
    store.close()
