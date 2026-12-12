import io
from pathlib import Path

import pytest

from src.core.chunk_store import ChunkStore
from src.ingestion.ingest import ingest


def _write_corpus(root: Path, pages: list[tuple[str, str, str]]) -> tuple[Path, Path]:
    # Builds a tiny manifest plus data folder laid out like the real one:
    # data/<department>/<source_path>.
    data_root = root / "data"
    lines = ["source_path,department,sha256"]
    for source_path, department, text in pages:
        lines.append(f"{source_path},{department},unused")
        page = data_root / department / source_path
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(text, encoding="utf-8")
    manifest = root / "manifest.csv"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest, data_root


PAGES = [
    # The source path starts with "engineering" AND the department is engineering, so the
    # file sits at data/engineering/engineering/oncall.md (as 95 real pages do).
    (
        "engineering/oncall.md",
        "engineering",
        "---\ntitle: On-call\n---\n\n## Rota\n\nThe on-call rota changes weekly — on Monday.\n",
    ),
    ("people/leave.md", "people", "---\ntitle: Leave\n---\n\nAsk your manager for leave.\n"),
]


def test_ingest_stores_each_page_with_its_department_and_title(tmp_path):
    manifest, data_root = _write_corpus(tmp_path, PAGES)
    store = ChunkStore(":memory:")

    stored = ingest(manifest, data_root, store)

    engineering = store.get_chunks(frozenset({"engineering"}))
    people = store.get_chunks(frozenset({"people"}))
    assert [c.document_id for c in engineering] == ["engineering/oncall.md"]
    assert engineering[0].title == "On-call"
    assert [c.title for c in people] == ["Leave"]
    # The return value is the number of chunks actually in the store.
    assert stored == store.count() == 2


def test_ingest_twice_replaces_instead_of_duplicating(tmp_path):
    manifest, data_root = _write_corpus(tmp_path, PAGES)
    store = ChunkStore(":memory:")

    first = ingest(manifest, data_root, store)
    second = ingest(manifest, data_root, store)

    assert first == second == store.count() == 2


def test_ingest_skips_a_page_that_has_no_chunks(tmp_path):
    # Only front matter: nothing to search, and the store refuses an empty replacement.
    pages = [("about/empty.md", "general", "---\ntitle: Empty\n---\n"), *PAGES]
    manifest, data_root = _write_corpus(tmp_path, pages)
    store = ChunkStore(":memory:")

    assert ingest(manifest, data_root, store) == 2


def test_ingest_fails_loudly_when_a_listed_page_is_missing(tmp_path):
    manifest, data_root = _write_corpus(tmp_path, PAGES)
    (data_root / "people" / "people" / "leave.md").unlink()

    with pytest.raises(FileNotFoundError):
        ingest(manifest, data_root, ChunkStore(":memory:"))


def test_ingest_rejects_an_unknown_department(tmp_path):
    manifest, data_root = _write_corpus(tmp_path, [("x.md", "legal", "Some text.\n")])

    with pytest.raises(ValueError):
        ingest(manifest, data_root, ChunkStore(":memory:"))


def test_ingest_reads_pages_as_utf8_whatever_the_os_default_is(tmp_path, monkeypatch):
    manifest, data_root = _write_corpus(tmp_path, PAGES)
    real_text_encoding = io.text_encoding

    # Simulate a Windows machine whose default is cp1252. Without this the test proves
    # nothing on a machine that already defaults to UTF-8.
    def cp1252_default(encoding, stacklevel=2):
        return "cp1252" if encoding is None else real_text_encoding(encoding, stacklevel)

    monkeypatch.setattr(io, "text_encoding", cp1252_default)
    store = ChunkStore(":memory:")

    ingest(manifest, data_root, store)

    # The em dash turns into three junk characters if it is decoded as cp1252.
    assert "weekly — on Monday" in store.get_chunks(frozenset({"engineering"}))[0].text
