import hashlib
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
        checksum = hashlib.sha256(
            text.encode("utf-8").replace(b"\r\n", b"\n")
        ).hexdigest()
        lines.append(f"{source_path},{department},{checksum}")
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
    # "people-group" is the real handbook folder for this department; a bare "people"
    # folder does not exist, and ingest now rejects a path it cannot map.
    (
        "people-group/leave.md",
        "people",
        "---\ntitle: Leave\n---\n\nAsk your manager for leave.\n",
    ),
]


def test_ingest_stores_each_page_with_its_department_and_title(tmp_path):
    manifest, data_root = _write_corpus(tmp_path, PAGES)
    store = ChunkStore(":memory:")

    stored = ingest(manifest, data_root, store).chunks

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

    first = ingest(manifest, data_root, store).chunks
    second = ingest(manifest, data_root, store).chunks

    # The first run stores two chunks. The unchanged second run stores none.
    assert first == store.count() == 2
    assert second == 0


def test_ingest_rejects_manifest_checksum_mismatch_without_replacing_chunks(tmp_path):
    manifest, data_root = _write_corpus(tmp_path, PAGES[:1])
    source_path = "engineering/oncall.md"
    page = data_root / "engineering" / source_path
    checksum = hashlib.sha256(page.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    manifest.write_text(
        "source_path,department,sha256\n"
        f"{source_path},engineering,{checksum}\n",
        encoding="utf-8",
    )
    store = ChunkStore(":memory:")
    try:
        ingest(manifest, data_root, store)
        original = store.get_chunks(frozenset({"engineering"}))

        manifest.write_text(
            "source_path,department,sha256\n"
            "engineering/oncall.md,engineering," + "0" * 64 + "\n",
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="checksum"):
            ingest(manifest, data_root, store)

        assert store.get_chunks(frozenset({"engineering"})) == original
    finally:
        store.close()


def test_ingest_replaces_chunks_when_page_content_changes(tmp_path):
    manifest, data_root = _write_corpus(tmp_path, PAGES[:1])
    source_path = "engineering/oncall.md"
    page = data_root / "engineering" / source_path
    store = ChunkStore(":memory:")
    try:
        ingest(manifest, data_root, store)
        page.write_text("The updated on-call policy is documented here.", encoding="utf-8")
        checksum = hashlib.sha256(page.read_bytes()).hexdigest()
        manifest.write_text(
            "source_path,department,sha256\n"
            f"{source_path},engineering,{checksum}\n",
            encoding="utf-8",
        )

        stored = ingest(manifest, data_root, store).chunks

        chunks = store.get_chunks(frozenset({"engineering"}))
        assert stored == len(chunks) == 1
        assert "updated on-call policy" in chunks[0].text
    finally:
        store.close()


def test_ingest_reprocesses_same_content_when_department_changes(tmp_path, monkeypatch):
    manifest, data_root = _write_corpus(
        tmp_path, [("finance/expenses.md", "finance", "Expense policy.")]
    )
    store = ChunkStore(":memory:")
    try:
        ingest(manifest, data_root, store)
        content = "Expense policy."
        new_page = data_root / "people" / "finance" / "expenses.md"
        new_page.parent.mkdir(parents=True, exist_ok=True)
        new_page.write_text(content, encoding="utf-8")
        checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()
        manifest.write_text(
            "source_path,department,sha256\nfinance/expenses.md,people,"
            f"{checksum}\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("src.ingestion.ingest.department_for", lambda _path: "people")

        stored = ingest(manifest, data_root, store).chunks

        assert stored == 1
        assert store.get_chunks(frozenset({"finance"})) == []
        assert [chunk.department for chunk in store.get_chunks(frozenset({"people"}))] == [
            "people"
        ]
    finally:
        store.close()


def test_ingest_skips_a_page_that_has_no_chunks(tmp_path):
    # Only front matter: nothing to search, and the store refuses an empty replacement.
    pages = [("about/empty.md", "general", "---\ntitle: Empty\n---\n"), *PAGES]
    manifest, data_root = _write_corpus(tmp_path, pages)
    store = ChunkStore(":memory:")

    assert ingest(manifest, data_root, store).chunks == 2


def test_ingest_fails_loudly_when_a_listed_page_is_missing(tmp_path):
    manifest, data_root = _write_corpus(tmp_path, PAGES)
    (data_root / "people" / "people-group" / "leave.md").unlink()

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


def test_ingest_rejects_a_row_whose_department_contradicts_its_path(tmp_path):
    # A chunk carries only its department as an access label, so a row that labels a
    # finance page "general" would expose it to every role. department_for already knows
    # the right answer; ingest must not accept a row that disagrees with it.
    manifest, data_root = _write_corpus(
        tmp_path, [("finance/expenses.md", "general", "Expense limits are 500.")]
    )
    store = ChunkStore(":memory:")

    try:
        with pytest.raises(ValueError):
            ingest(manifest, data_root, store)

        # Fail closed: nothing from a rejected manifest may reach the store.
        assert store.count() == 0
    finally:
        store.close()


def test_ingest_rejects_a_path_that_escapes_the_data_folder(tmp_path):
    # "finance/../private.md" joined onto data/finance/ resolves outside that folder,
    # so a manifest could read any file on disk.
    manifest, data_root = _write_corpus(
        tmp_path, [("finance/../private.md", "finance", "secret")]
    )
    store = ChunkStore(":memory:")

    try:
        with pytest.raises(ValueError):
            ingest(manifest, data_root, store)
    finally:
        store.close()


def test_ingest_rejects_a_path_outside_the_handbook_mapping(tmp_path):
    # An unmapped folder has no department at all, so it must never be ingested.
    manifest, data_root = _write_corpus(
        tmp_path, [("security/private.md", "general", "secret")]
    )
    store = ChunkStore(":memory:")

    try:
        with pytest.raises(ValueError):
            ingest(manifest, data_root, store)
    finally:
        store.close()


def test_ingest_checks_the_path_before_touching_the_disk(tmp_path):
    # The data folder does not exist here. A row must be refused on its path alone, so if
    # the file were read first this would raise FileNotFoundError and hide the real reason
    # for the refusal — and a traversing path would already have been opened.
    manifest = tmp_path / "manifest.csv"
    manifest.write_text(
        "source_path,department,sha256\nsecurity/private.md,general,unused\n",
        encoding="utf-8",
    )
    store = ChunkStore(":memory:")

    try:
        with pytest.raises(ValueError):
            ingest(manifest, tmp_path / "data", store)
    finally:
        store.close()
