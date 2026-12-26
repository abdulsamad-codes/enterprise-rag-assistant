import math
import sqlite3
import struct
import sys
from array import array
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from pathlib import Path

from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk


# Columns that older databases lack, by table, each with the type it is added with.
_ADDED_COLUMNS = {"chunks": {"page": "INTEGER", "section": "TEXT"}}

# Added only when embeddings are on (docs/09-embeddings-design.md, section 4). In the page's own
# rows, so replacing or deleting the page cannot leave its vectors behind.
_VECTOR_COLUMNS = {"chunks": {"vector": "BLOB"}, "documents": {"vector_version": "TEXT"}}

# How many numbers the embedding model gives for one text.
VECTOR_LENGTH = 384

# 32-bit numbers in a fixed byte order, so the file can move to another kind of computer.
_VECTOR_FORMAT = struct.Struct(f"<{VECTOR_LENGTH}f")


@dataclass(frozen=True)
class PageVectors:
    """The vectors of one page, by chunk ID, made from the text that has this checksum."""

    document_id: str
    checksum: str
    vectors: Mapping[str, Sequence[float]]


@dataclass(frozen=True)
class DocumentChange:
    """What the store shall hold for one document from now on. Without chunks, it is removed."""

    document_id: str
    chunks: Sequence[Chunk] = ()
    checksum: str | None = None


def _row(chunk: Chunk) -> tuple:
    # The order of Chunk's own fields, which every statement on whole chunks uses.
    return (
        chunk.chunk_id,
        chunk.document_id,
        chunk.department,
        chunk.text,
        chunk.title,
        chunk.page,
        chunk.section,
    )


def _pack(chunk_id: str, vector: Sequence[float]) -> bytes:
    try:
        # Refuses a wrong length, anything but numbers, and numbers too large for 32 bits.
        packed = _VECTOR_FORMAT.pack(*vector)
        # NaN and infinity are numbers to struct, but would spoil every comparison.
        valid = all(map(math.isfinite, vector))
    except (struct.error, TypeError, OverflowError):
        valid = False
    if not valid:
        raise ValueError(f"The vector of {chunk_id} must be {VECTOR_LENGTH} finite numbers")
    return packed


def _unpack(chunk_id: str, stored: object) -> array:
    # A short vector would shift all later ones onto the wrong chunks once they are read as
    # one block, and so onto the wrong departments.
    if not isinstance(stored, bytes) or len(stored) != _VECTOR_FORMAT.size:
        raise ValueError(f"The stored vector of {chunk_id} is damaged")
    vector = array("f", stored)
    if sys.byteorder == "big":
        vector.byteswap()
    # NaN and infinity can only come from damage, because _pack refuses them. One such number
    # makes this sum NaN or infinite too, and this is much faster than looking at each number.
    if not math.isfinite(math.sumprod(vector, vector)):
        raise ValueError(f"The stored vector of {chunk_id} is damaged")
    return vector


def _require_version(version: str) -> None:
    # None would match the pages that have no vectors.
    if not isinstance(version, str) or not version:
        raise ValueError("The vector version must be a non-empty string")


def _require_known(departments: Set[str]) -> None:
    # Reject every unknown department instead of silently dropping one value.
    unknown_departments = sorted(departments - KNOWN_DEPARTMENTS)
    if unknown_departments:
        raise ValueError(
            "Unknown departments: " + ", ".join(unknown_departments)
        )


class ChunkStore:
    def __init__(
        self, db_path: str, *, must_exist: bool = False, vectors: bool = False
    ) -> None:
        if must_exist:
            # Readers use this: a plain connect would create an empty database in place of a
            # missing one. "rw" rather than "ro", because SQLite may first have to undo a
            # write that a crashed process left half done. A reader never adds columns, so a
            # database without vectors is an error when they are asked for.
            uri = Path(db_path).resolve().as_uri() + "?mode=rw"
            self._connection = sqlite3.connect(uri, uri=True)
            return
        # Open the SQLite database, including the in-memory database used by tests.
        self._connection = sqlite3.connect(db_path)
        # Create the chunk table once while preserving any existing stored rows.
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS chunks (
                chunk_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                department TEXT NOT NULL,
                text TEXT NOT NULL,
                title TEXT,
                page INTEGER,
                section TEXT
            )
            """
        )
        self._add_missing_columns(_ADDED_COLUMNS)
        # Keep ingestion fingerprints separate from chunks so a legacy store can be
        # upgraded without inventing checksums for existing content.
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS documents (
                document_id TEXT PRIMARY KEY,
                checksum TEXT NOT NULL,
                department TEXT NOT NULL
            )
            """
        )
        # Without it, every replaced or deleted document is looked for in the whole table. All
        # changes of a run are saved together, so the service would wait for all those searches.
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS chunks_by_document ON chunks (document_id)"
        )
        if vectors:
            self._add_missing_columns(_VECTOR_COLUMNS)
        # Commit the schema creation so the database is ready for later operations.
        self._connection.commit()

    def _add_missing_columns(self, wanted: dict[str, dict[str, str]]) -> None:
        # The rows of an older database stay as they are. A new CHUNKING_VERSION makes the same
        # ingestion chunk every Markdown page again, which fills in the sections.
        if not self._missing_columns(wanted):
            return
        with self._connection:
            # Another program may be doing the same, so look again once nobody else can write.
            self._connection.execute("BEGIN IMMEDIATE")
            for table, name in self._missing_columns(wanted):
                # All parts come from the constants above, never from outside.
                self._connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {name} {wanted[table][name]}"
                )

    def _missing_columns(self, wanted: dict[str, dict[str, str]]) -> list[tuple[str, str]]:
        missing = []
        for table, columns in wanted.items():
            present = {row[1] for row in self._connection.execute(f"PRAGMA table_info({table})")}
            missing += [(table, name) for name in columns if name not in present]
        return missing

    def count(self) -> int:
        # Query the number of stored chunks rather than returning the result row.
        row = self._connection.execute("SELECT COUNT(*) FROM chunks").fetchone()
        # SQLite always returns one count row for this query.
        return int(row[0])

    def document_ids(self) -> set[str]:
        # Read both tables: chunks stored without a checksum have no documents row, and
        # missing them here would leave them searchable after they leave the manifest.
        rows = self._connection.execute(
            "SELECT document_id FROM chunks UNION SELECT document_id FROM documents"
        )
        return {row[0] for row in rows}

    def stored_labels(self) -> dict[str, set[str]]:
        """Return the departments on the chunks of each document. A document without chunks has none."""
        labels = {row[0]: set() for row in self._connection.execute(
            "SELECT document_id FROM documents"
        )}
        for document_id, department in self._connection.execute(
            "SELECT DISTINCT document_id, department FROM chunks"
        ):
            labels.setdefault(document_id, set()).add(department)
        return labels

    def get_document_state(self, document_id: str) -> tuple[str, str] | None:
        # Missing metadata means the document must be processed again.
        row = self._connection.execute(
            "SELECT checksum, department FROM documents WHERE document_id = ?",
            (document_id,),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def replace_document(
        self, document_id: str, chunks: list[Chunk], *, checksum: str | None = None
    ) -> None:
        # Prevent an accidental empty replacement from deleting a document's stored content.
        if not chunks:
            raise ValueError("Cannot replace a document with an empty chunk list")
        self.apply_changes([DocumentChange(document_id, chunks, checksum)])

    def delete_document(self, document_id: str, *, run: int | None = None) -> None:
        self.apply_changes([DocumentChange(document_id)], run=run)

    def start_run(self) -> int:
        """Return the number of a new ingest run. Every run with a lower number is now old."""
        with self._connection:
            # Locked first, so two runs that start together cannot get the same number.
            self._connection.execute("BEGIN IMMEDIATE")
            run = self._latest_run() + 1
            # A number that SQLite keeps in the file for its user, so no table is needed. It
            # is an int, and a PRAGMA takes no parameters.
            self._connection.execute(f"PRAGMA user_version = {run:d}")
        return run

    def _latest_run(self) -> int:
        return self._connection.execute("PRAGMA user_version").fetchone()[0]

    def apply_changes(
        self, changes: Iterable[DocumentChange], *, run: int | None = None
    ) -> None:
        """Save all changes, or none of them if one is refused or cannot be written.

        Another program, such as the running service, sees the store before all of them or
        after all of them, never in between.

        With the number of a run, nothing is written once a newer run has started: its manifest
        is newer, so this one could bring back a page that was withdrawn.
        """
        # Finished before the transaction: whoever makes the changes may need a long time.
        changes = list(changes)
        for change in changes:
            self._check(change)
        with self._connection:
            if run is not None:
                # Locked before the check, so no run can start between it and the first change.
                self._connection.execute("BEGIN IMMEDIATE")
                if self._latest_run() != run:
                    raise ValueError(
                        "a newer ingest run has started, so this one stopped; if the newer one "
                        "did not finish, run ingest again"
                    )
            for change in changes:
                self._write(change)

    @staticmethod
    def _check(change: DocumentChange) -> None:
        # Reject mismatched document ownership before entering the transaction.
        mismatched = [
            chunk.chunk_id
            for chunk in change.chunks
            if chunk.document_id != change.document_id
        ]
        if mismatched:
            raise ValueError(
                "Chunk document_id does not match replacement document_id: "
                + ", ".join(sorted(mismatched))
            )

        # Reject labels outside the shared department allowlist before storage.
        departments = {chunk.department for chunk in change.chunks}
        _require_known(departments)

        # A fingerprint must describe one department and a real checksum.
        if change.checksum is not None:
            if not isinstance(change.checksum, str) or not change.checksum:
                raise ValueError("Checksum must be a non-empty string")
            if len(departments) != 1:
                raise ValueError("A fingerprint requires one document department")

    def _write(self, change: DocumentChange) -> None:
        """Write one change. The caller holds the transaction."""
        self._connection.execute(
            "DELETE FROM chunks WHERE document_id = ?", (change.document_id,)
        )
        # Clear stale metadata even when a caller replaces chunks without a checksum. A deleted
        # document must never be treated as unchanged on the next ingest.
        self._connection.execute(
            "DELETE FROM documents WHERE document_id = ?", (change.document_id,)
        )
        self._connection.executemany(
            """
            INSERT INTO chunks (
                chunk_id, document_id, department, text, title, page, section
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            map(_row, change.chunks),
        )
        if change.checksum is not None:
            self._connection.execute(
                "INSERT INTO documents (document_id, checksum, department) VALUES (?, ?, ?)",
                (change.document_id, change.checksum, change.chunks[0].department),
            )

    def get_chunks(
        self, departments: frozenset[str], known: Mapping[str, Chunk] | None = None
    ) -> list[Chunk]:
        """Return the permitted chunks, ordered by document and chunk ID.

        A stored chunk that equals the one in `known` is returned as that same object, so a
        caller that already has most of them does not hold every text twice.
        """
        _require_known(departments)

        # An empty allowlist means no chunks may be retrieved.
        if not departments:
            return []

        # Interpolate only generated placeholders; department values remain parameters.
        placeholders = ", ".join("?" for _ in departments)
        # Fetch only permitted chunks in deterministic document and chunk order.
        rows = self._connection.execute(
            f"""
            SELECT chunk_id, document_id, department, text, title, page, section
            FROM chunks
            WHERE department IN ({placeholders})
            ORDER BY document_id, chunk_id
            """,
            tuple(departments),
        )
        known = known or {}
        chunks = []
        # One row at a time: a list of all rows would be the second copy of the texts.
        for row in rows:
            chunk = known.get(row[0])
            # Compared in full. A checksum would not do: a page can be stored without one.
            if chunk is None or _row(chunk) != row:
                # Column order matches Chunk fields, so unpacking preserves every stored value.
                chunk = Chunk(*row)
            chunks.append(chunk)
        return chunks

    def save_vectors(self, pages: Iterable[PageVectors], version: str) -> None:
        """Save the vectors of a group of pages: all of them, or none if one is refused.

        Raises ValueError if a page changed or was deleted since its text was read, if its
        vectors are not exactly those of its stored chunks, or if a vector is not valid.
        """
        _require_version(version)
        # Producing the pages may run the model for minutes. Finish that before taking the lock,
        # or no other program could write in the meantime.
        pages = list(pages)
        with self._connection:
            # Locked before the checks, so no page can change between its check and its update.
            self._connection.execute("BEGIN IMMEDIATE")
            # Read once per group: document_id has no index, so asking page by page would
            # search the whole table every time.
            stored_ids: dict[str, set[str]] = {}
            for document_id, chunk_id in self._connection.execute(
                "SELECT document_id, chunk_id FROM chunks"
            ):
                stored_ids.setdefault(document_id, set()).add(chunk_id)

            for page in pages:
                state = self.get_document_state(page.document_id)
                # The checksum shows that the vectors were made from the text stored now. A
                # page without one has no state, so nothing could show that.
                if state is None or state[0] != page.checksum:
                    raise ValueError(f"{page.document_id} is not stored with this checksum")
                if stored_ids.get(page.document_id) != set(page.vectors):
                    raise ValueError(f"The vectors do not match the chunks of {page.document_id}")
                rows = [(_pack(key, vector), key) for key, vector in page.vectors.items()]
                self._connection.executemany(
                    "UPDATE chunks SET vector = ? WHERE chunk_id = ?", rows
                )
                self._connection.execute(
                    "UPDATE documents SET vector_version = ? WHERE document_id = ?",
                    (version, page.document_id),
                )

    def get_vectors(self, departments: frozenset[str], version: str) -> dict[str, array]:
        """Return the permitted vectors of this version by chunk ID, in get_chunks order."""
        _require_version(version)
        _require_known(departments)
        if not departments:
            return {}

        placeholders = ", ".join("?" for _ in departments)
        rows = self._connection.execute(
            f"""
            SELECT chunks.chunk_id, chunks.vector
            FROM chunks JOIN documents USING (document_id)
            WHERE chunks.department IN ({placeholders}) AND documents.vector_version = ?
            ORDER BY chunks.document_id, chunks.chunk_id
            """,
            (*departments, version),
        )
        return {chunk_id: _unpack(chunk_id, stored) for chunk_id, stored in rows}

    def get_chunks_and_vectors(
        self, departments: frozenset[str], version: str
    ) -> tuple[list[Chunk], dict[str, array]]:
        """Return get_chunks and get_vectors, both as they were at one moment.

        A database from before vectors were switched on has none. That is not an error here:
        every page still needs them, which the caller sees from the empty result.
        """
        # Without the transaction, ingest could replace a page between the two reads. Its old
        # text would then be found by the meaning of its new one.
        self._connection.execute("BEGIN")
        try:
            chunks = self.get_chunks(departments)
            if self._missing_columns(_VECTOR_COLUMNS):
                return chunks, {}
            return chunks, self.get_vectors(departments, version)
        finally:
            self._connection.rollback()  # Nothing was written; this only ends the reading.

    def pages_without_vectors(self, version: str) -> list[tuple[str, str | None]]:
        """Return the ID and checksum of each page that has no vectors of this version."""
        _require_version(version)
        # IS NOT also finds pages with no version. LEFT JOIN also finds pages stored without a
        # checksum: they cannot get vectors, and hiding them would make the store look complete.
        return self._connection.execute(
            """
            SELECT DISTINCT chunks.document_id, documents.checksum
            FROM chunks LEFT JOIN documents USING (document_id)
            WHERE documents.vector_version IS NOT ?
            ORDER BY chunks.document_id
            """,
            (version,),
        ).fetchall()

    def close(self) -> None:
        # Release the SQLite connection and its associated database resources.
        self._connection.close()
