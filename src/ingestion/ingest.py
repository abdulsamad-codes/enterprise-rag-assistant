import csv
import hashlib
from pathlib import Path

from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import CHUNKING_VERSION, chunk_document
from src.ingestion.departments import department_for
from src.ingestion.manifest import MANIFEST_COLUMNS, is_link

# One run may remove at most this share of the stored documents unless the caller raises
# it. A truncated manifest looks exactly like a large, deliberate removal.
DEFAULT_MAX_REMOVED_SHARE = 0.2


def _page_path(data_root: Path, department: str, source_path: str) -> Path:
    """Return where a page lies, and refuse a link anywhere below the data folder.

    The folder decides who may read a page, so a link could show a restricted file at an
    open path. The data folder itself may be a link: whoever runs the command chose it.
    """
    path = data_root
    for part in (department, *source_path.split("/")):
        path = path / part
        if is_link(path):
            raise ValueError(
                f"Page {source_path!r} is reached through a link inside the data folder; "
                "replace the link with a real copy"
            )
    return path


def ingest(
    manifest_path: Path,
    data_root: Path,
    store: ChunkStore,
    *,
    max_removed_share: float = DEFAULT_MAX_REMOVED_SHARE,
) -> int:
    """Make the store match the manifest; return the number of chunks stored on this run."""
    # Written so that NaN fails: every comparison with it is false, so it would otherwise
    # switch the removal limit off without a word.
    if not 0 <= max_removed_share <= 1:
        raise ValueError(f"max_removed_share must be between 0 and 1, got {max_removed_share}")
    # newline="" is what the csv module expects, so line endings are handled by it.
    with manifest_path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        # A manifest missing a column, or missing its header entirely, used to read as a
        # manifest with no rows: the loop below never ran, ingest returned 0, and the
        # caller saw a successful run that had silently stored nothing. Checked before any row is read, so a malformed manifest
        # cannot change the store at all (design rule 3: fail closed).
        header = reader.fieldnames
        if header is None:
            raise ValueError(f"Manifest {str(manifest_path)!r} has no header row")
        missing = [column for column in MANIFEST_COLUMNS if column not in header]
        if missing:
            raise ValueError(
                f"Manifest {str(manifest_path)!r} is missing the "
                f"{', '.join(repr(column) for column in missing)} column(s)"
            )
        rows = list(reader)

    # Unlisted pages are removed below, so an empty manifest would mean "delete everything".
    # That is far more likely to be a broken file than a decision, so no limit allows it.
    if not rows:
        raise ValueError(f"Manifest {str(manifest_path)!r} lists no pages")

    # Every row is checked before anything changes, so a manifest that is going to be
    # refused cannot first remove or replace documents.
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

    # A page's department comes from its path, so restricting a page means moving it. The
    # copy under the old path keeps its old, wider department and must go (FR-14).
    stored_ids = store.document_ids()
    removed = stored_ids - {row["source_path"] for row in rows}
    if removed and len(removed) / len(stored_ids) > max_removed_share:
        raise ValueError(
            f"Manifest would remove {len(removed)} of {len(stored_ids)} stored documents, "
            f"over the limit of {max_removed_share:.0%}; "
            "raise --max-removed-share if this is intended"
        )
    # Removed before any page is loaded: if a later page fails, access has still been
    # withdrawn. Sorted so an interrupted run always stops in the same order.
    for document_id in sorted(removed):
        store.delete_document(document_id)

    stored = 0
    for row in rows:
        source_path, department = row["source_path"], row["department"]
        # Pages live at data/<department>/<source_path>. The source path is the handbook's
        # own path, so data/engineering/engineering/... is correct, not a doubled folder.
        # A listed page that is missing raises FileNotFoundError: never skip it silently.
        # Read once so the bytes checked against the manifest are the bytes ingested.
        page_bytes = _page_path(data_root, department, source_path).read_bytes()
        # Manifest hashes normalize Windows line endings for portable comparisons.
        actual_checksum = hashlib.sha256(page_bytes.replace(b"\r\n", b"\n")).hexdigest()
        if actual_checksum != row["sha256"]:
            raise ValueError(f"Manifest checksum mismatch for {source_path!r}")

        # Match Path.read_text's UTF-8 and universal-newline decoding behavior.
        text = page_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        # The chunks depend on the rules as well as the text. Databases from before the
        # version was stored hold the bare checksum, which never matches.
        fingerprint = f"{CHUNKING_VERSION}:{actual_checksum}"
        if store.get_document_state(source_path) == (fingerprint, department):
            # Reuse chunks when the rules, content and access department are unchanged.
            continue
        chunks = chunk_document(source_path, department, text)
        # An empty changed page must remove old searchable chunks instead of leaving stale text.
        if not chunks:
            store.delete_document(source_path)
            continue
        store.replace_document(source_path, chunks, checksum=fingerprint)
        stored += len(chunks)
    return stored
