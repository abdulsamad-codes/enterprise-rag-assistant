"""What `ingest` prints when it has finished."""

import csv
import hashlib

import pytest

from src import cli

LONG = "word " * 30


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    """Ingest exactly these pages into the same database, and return what was printed."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "MANIFEST_PATH", tmp_path / "manifest.csv")
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path / "data")

    def ingest(pages, *options):
        rows = [["source_path", "department", "sha256"]]
        for name, text in pages.items():
            file = tmp_path / "data" / "general" / "company" / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(text.encode())
            rows.append([f"company/{name}", "general", hashlib.sha256(text.encode()).hexdigest()])
        with (tmp_path / "manifest.csv").open("w", newline="", encoding="utf-8") as output:
            csv.writer(output).writerows(rows)
        assert cli.main(["ingest", "--db", "chunks.db", *options]) == 0
        return capsys.readouterr().out.splitlines()

    return ingest


def test_a_first_run_counts_what_it_loaded(run):
    assert run({"a.md": LONG, "b.md": f"{LONG}\n\n## Two\n\n{LONG}"}) == [
        "2 documents checked: 2 loaded, 0 already up to date",
        "chunks.db holds 3 chunks",
    ]


def test_a_run_with_nothing_to_do_says_that_everything_is_up_to_date(run):
    pages = {"a.md": LONG, "b.md": LONG}
    run(pages)

    # "ingested 0 chunks" read like a failure.
    assert run(pages) == [
        "2 documents checked: 0 loaded, 2 already up to date",
        "chunks.db holds 2 chunks",
    ]


def test_only_changed_documents_count_as_loaded(run):
    run({"a.md": LONG, "b.md": LONG})

    assert run({"a.md": LONG, "b.md": LONG + "more", "c.md": LONG}) == [
        "3 documents checked: 2 loaded, 1 already up to date",
        "chunks.db holds 3 chunks",
    ]


def test_a_document_without_text_is_not_counted_as_loaded(run):
    # Nobody can find it, so the person who loads the documents has to know.
    assert run({"a.md": LONG, "b.md": "---\ntitle: Empty\n---\n"}) == [
        "2 documents checked: 1 loaded, 0 already up to date, 1 without text",
        "chunks.db holds 1 chunk",
    ]


def test_removed_documents_are_still_reported(run):
    run({"a.md": LONG, "b.md": LONG})

    assert run({"a.md": LONG}, "--max-removed-share", "0.5") == [
        "1 document checked: 0 loaded, 1 already up to date",
        "removed 1 document",
        "chunks.db holds 1 chunk",
    ]


def test_large_numbers_are_easy_to_read(run):
    page = "\n\n".join(f"## Part {number}\n\n{LONG}" for number in range(1200))

    assert run({"a.md": page})[-1] == "chunks.db holds 1,200 chunks"
