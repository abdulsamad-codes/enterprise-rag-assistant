import csv
from pathlib import Path

from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import chunk_document
from src.ingestion.departments import department_for


def ingest(manifest_path: Path, data_root: Path, store: ChunkStore) -> int:
    """Chunk every page listed in the manifest into the store; return the chunk count."""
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
        # UTF-8 is explicit because Windows would otherwise decode with cp1252.
        text = (data_root / department / source_path).read_text(encoding="utf-8")
        chunks = chunk_document(source_path, department, text)
        # A page with no searchable text has nothing to store, and the store rejects
        # an empty replacement.
        if not chunks:
            continue
        store.replace_document(source_path, chunks)
        stored += len(chunks)
    return stored
