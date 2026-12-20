"""Strict specifications for filesystem and ingestion safety gaps."""

import hashlib

import pytest

from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk
from src.ingestion.ingest import ingest
from src.ingestion.manifest import build_manifest


def _manifest(path, rows):
    # Known pages get their actual hash so later invalid rows reach their own check.
    data_root = path.parent / "data"
    lines = ["source_path,department,sha256"]
    for source, department in rows:
        page = data_root / department / source
        checksum = (
            hashlib.sha256(page.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            if page.is_file()
            else "0" * 64
        )
        lines.append(f"{source},{department},{checksum}")
    path.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )


@pytest.mark.xfail(strict=True, reason="Ingestion follows symlinks outside the department directory")
def test_page_symlink_cannot_read_outside_its_department(tmp_path):
    private = tmp_path / "private.md"
    private.write_text("Private finance text", encoding="utf-8")
    data = tmp_path / "data"
    link = data / "general" / "company" / "policy.md"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(private)
    except OSError:
        # Some Windows configurations do not permit creating symlinks.
        pytest.skip("Symlink creation is unavailable")
    manifest = tmp_path / "manifest.csv"
    _manifest(manifest, [("company/policy.md", "general")])
    store = ChunkStore(":memory:")
    try:
        with pytest.raises(ValueError):
            ingest(manifest, data, store)
        assert store.count() == 0
    finally:
        store.close()


@pytest.mark.xfail(strict=True, reason="A later invalid row leaves earlier documents changed")
def test_invalid_manifest_does_not_change_previously_stored_documents(tmp_path):
    source = "finance/expenses.md"
    page = tmp_path / "data" / "finance" / source
    page.parent.mkdir(parents=True)
    page.write_text("New expense policy", encoding="utf-8")
    manifest = tmp_path / "manifest.csv"
    _manifest(manifest, [(source, "finance"), ("security/private.md", "general")])
    original = Chunk(source + "#000", source, "finance", "Old expense policy")
    store = ChunkStore(":memory:")
    try:
        store.replace_document(source, [original])

        with pytest.raises(ValueError):
            ingest(manifest, tmp_path / "data", store)

        assert store.get_chunks(frozenset({"finance"})) == [original]
    finally:
        store.close()


@pytest.mark.xfail(strict=True, reason="Manifest building tries to read directories ending in .md")
def test_directories_with_markdown_suffix_are_not_read_as_pages(tmp_path):
    root = tmp_path / "handbook"
    page = root / "finance" / "folder.md" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text("Expense policy", encoding="utf-8")

    selected = build_manifest(
        root, tmp_path / "manifest.csv", targets={"finance": 1}, minimum_words=1
    )

    assert [candidate.source_path for candidate in selected] == ["finance/folder.md/page.md"]
