import csv
import hashlib
from pathlib import Path

from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import chunk_document
from src.ingestion.departments import department_for


def ingest(manifest_path: Path, data_root: Path, store: ChunkStore) -> int:
    """Update listed pages and return the number of chunks stored on this run."""
    # newline="" is what the csv module expects, so line endings are handled by it.
    with manifest_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    # Known limit: only pages in the manifest are replaced. A page removed from it keeps
    # its old (stale) chunks until the store gets per-document deletion.
    stored = 0
    for row in rows:
        source_path, department = row["source_path"], row["department"]
        # The department is a chunk's only access label, so a row that disagrees with the
        # path's real department would hand a restricted page to every role. department_for
        # also rejects traversal ("finance/../x.md") and unmapped folders, so this runs
        # before the file is read: an unsafe row never reaches the disk at all.
        expected_department = department_for(source_path)
        if expected_department != department:
            raise ValueError(
                f"Manifest row {source_path!r} is labelled {department!r} "
                f"but its path belongs to {expected_department!r}"
            )
        # Pages live at data/<department>/<source_path>. The source path is the handbook's
        # own path, so data/engineering/engineering/... is correct, not a doubled folder.
        # A listed page that is missing raises FileNotFoundError: never skip it silently.
        # Read once so the bytes checked against the manifest are the bytes ingested.
        page_bytes = (data_root / department / source_path).read_bytes()
        # Manifest hashes normalize Windows line endings for portable comparisons.
        actual_checksum = hashlib.sha256(page_bytes.replace(b"\r\n", b"\n")).hexdigest()
        if actual_checksum != row["sha256"]:
            raise ValueError(f"Manifest checksum mismatch for {source_path!r}")

        # Match Path.read_text's UTF-8 and universal-newline decoding behavior.
        text = page_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        if store.get_document_state(source_path) == (actual_checksum, department):
            # Reuse chunks when content and its access department are unchanged.
            continue
        chunks = chunk_document(source_path, department, text)
        # An empty changed page must remove old searchable chunks instead of leaving stale text.
        if not chunks:
            store.delete_document(source_path)
            continue
        store.replace_document(source_path, chunks, checksum=actual_checksum)
        stored += len(chunks)
    return stored
