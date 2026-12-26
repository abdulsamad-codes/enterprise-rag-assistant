import codecs
import csv
from dataclasses import dataclass
from pathlib import Path

from src.core.chunk_store import ChunkStore, DocumentChange, PageVectors
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import CHUNKING_VERSION, Chunk, chunk_document, chunk_pdf
from src.ingestion.departments import department_for
from src.ingestion.manifest import MANIFEST_COLUMNS, is_link, is_regular_file, page_sha256
from src.ingestion.pdf_reader import PDF_VERSION, PdfError, is_pdf, read_pdf
from src.retrieval.embeddings import EmbeddingModel, text_of

# One run may remove at most this share of the stored documents unless the caller raises
# it. A truncated manifest looks exactly like a large, deliberate removal.
DEFAULT_MAX_REMOVED_SHARE = 0.2

# How many pages get their vectors in one save. The service builds its index again after a
# save, so not page by page. An interrupted run loses at most the work on one group.
PAGES_PER_GROUP = 20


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
    # A missing page raises FileNotFoundError here.
    if not is_regular_file(path):
        raise ValueError(f"Page {source_path!r} is not a regular file, so it was not opened")
    return path


def _chunks(source_path: str, department: str, page_bytes: bytes) -> list[Chunk]:
    if not is_pdf(source_path):
        # Match Path.read_text's UTF-8 and universal-newline decoding behavior. "-sig" leaves out
        # the invisible mark that some editors put first, which would hide the title.
        text = page_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        return chunk_document(source_path, department, text)
    try:
        pages = read_pdf(page_bytes)
    except PdfError as error:
        # Building the manifest leaves such files out, so something changed since then.
        raise ValueError(f"Page {source_path!r} cannot be used: {error}") from None
    return chunk_pdf(source_path, department, pages)


@dataclass
class IngestReport:
    """What one run did, for any caller: the command line today, other tools later."""

    chunks: int = 0  # Stored on this run, not the total in the store.
    loaded: int = 0
    unchanged: int = 0
    empty: int = 0  # Documents without text, which no search can find.
    removed: int = 0
    embedded: int = 0  # Pages given new vectors, also pages whose text did not change.


def ingest(
    manifest_path: Path,
    data_root: Path,
    store: ChunkStore,
    *,
    max_removed_share: float = DEFAULT_MAX_REMOVED_SHARE,
    model: EmbeddingModel | None = None,
) -> IngestReport:
    """Make the store match the manifest, and report what this run did.

    If a page fails, the store keeps the previous text of every page. Only access that was taken
    away stays away: pages that left the manifest or moved to another department.

    With a model, every page then gets current vectors. The store must be opened with vectors.
    """
    # Written so that NaN fails: every comparison with it is false, so it would otherwise
    # switch the removal limit off without a word.
    if not 0 <= max_removed_share <= 1:
        raise ValueError(f"max_removed_share must be between 0 and 1, got {max_removed_share}")
    # Before the manifest is read, so the run with the highest number has the newest manifest.
    run = store.start_run()
    # newline="" is what the csv module expects, so line endings are handled by it.
    with manifest_path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        # A manifest missing a column, or missing its header entirely, used to read as a
        # manifest with no rows: the loop below never ran, ingest reported no error, and the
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
        store.delete_document(document_id, run=run)

    # The same for a listed page whose department changed: it is loaded again below, but until
    # then its old readers must not keep it. Read from the chunks, which decide who may read,
    # because a damaged database can say something else in the page's own record. A page that
    # lost all its chunks goes too, or it would look unchanged and never come back.
    # Not counted against the removal limit, which is there for pages missing from the manifest.
    labels = store.stored_labels()
    for row in rows:
        source_path, department = row["source_path"], row["department"]
        if source_path in labels and labels[source_path] != {department}:
            store.delete_document(source_path, run=run)

    report = IngestReport(removed=len(removed))
    # Collected first and saved together, so a page that fails cannot leave a mix of old and new.
    changes: list[DocumentChange] = []
    for row in rows:
        source_path, department = row["source_path"], row["department"]
        # Pages live at data/<department>/<source_path>. The source path is the handbook's
        # own path, so data/engineering/engineering/... is correct, not a doubled folder.
        # A listed page that is missing raises FileNotFoundError: never skip it silently.
        # Read once so the bytes checked against the manifest are the bytes ingested.
        page_bytes = _page_path(data_root, department, source_path).read_bytes()
        actual_checksum = page_sha256(source_path, page_bytes)
        if actual_checksum != row["sha256"]:
            raise ValueError(f"Manifest checksum mismatch for {source_path!r}")

        # The chunks depend on the rules as well as the text. Databases from before the
        # version was stored hold the bare checksum, which never matches.
        fingerprint = f"{CHUNKING_VERSION}:{actual_checksum}"
        if is_pdf(source_path):
            # A PDF also depends on how its text is read. Markdown pages keep their fingerprint.
            fingerprint = f"pdf{PDF_VERSION}:{fingerprint}"
        elif page_bytes.startswith(codecs.BOM_UTF8):
            # Earlier versions kept the mark in the text. Only these pages must be read again,
            # so they get their own fingerprint instead of a new CHUNKING_VERSION for all.
            fingerprint = f"mark:{fingerprint}"
        if store.get_document_state(source_path) == (fingerprint, department):
            # Reuse chunks when the rules, content and access department are unchanged.
            report.unchanged += 1
            continue
        chunks = _chunks(source_path, department, page_bytes)
        # An empty changed page must remove old searchable chunks instead of leaving stale text.
        if not chunks:
            changes.append(DocumentChange(source_path))
            report.empty += 1
            continue
        changes.append(DocumentChange(source_path, chunks, fingerprint))
        report.loaded += 1
        report.chunks += len(chunks)
    store.apply_changes(changes, run=run)

    # Last, because the model can need many minutes and can fail. By now withdrawn access is
    # gone and every text is current, so neither ever waits for it.
    if model is not None:
        report.embedded = _embed(store, model)
    return report


def _embed(store: ChunkStore, model: EmbeddingModel) -> int:
    """Give each page without current vectors new ones, and return how many pages that was."""
    # Asked of the store, not taken from this run: it also finds pages that an interrupted run
    # left, and pages that changed while embeddings were off.
    due = store.pages_without_vectors(model.version)
    if not due:
        return 0

    # Read after the checksums above. If a page changes in between, or later while the model
    # works, its checksum no longer fits and save_vectors refuses the group.
    chunks: dict[str, list[Chunk]] = {}
    for chunk in store.get_chunks(KNOWN_DEPARTMENTS):
        chunks.setdefault(chunk.document_id, []).append(chunk)

    for start in range(0, len(due), PAGES_PER_GROUP):
        group = [
            PageVectors(
                document_id,
                checksum,
                # A page deleted since then has no chunks here, and is refused by its name.
                {
                    chunk.chunk_id: model.embed(text_of(chunk))
                    for chunk in chunks.get(document_id, [])
                },
            )
            for document_id, checksum in due[start : start + PAGES_PER_GROUP]
        ]
        store.save_vectors(group, model.version)
    return len(due)
