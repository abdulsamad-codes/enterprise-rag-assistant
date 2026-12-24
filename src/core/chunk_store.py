import sqlite3
from pathlib import Path

from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk


# Columns that older databases lack, each with the type it is added with.
_ADDED_COLUMNS = {"page": "INTEGER", "section": "TEXT"}


class ChunkStore:
    def __init__(self, db_path: str, *, must_exist: bool = False) -> None:
        if must_exist:
            # Readers use this: a plain connect would create an empty database in place of a
            # missing one. "rw" rather than "ro", because SQLite may first have to undo a
            # write that a crashed process left half done.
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
        self._add_missing_columns()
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
        # Commit the schema creation so the database is ready for later operations.
        self._connection.commit()

    def _add_missing_columns(self) -> None:
        # The rows of an older database stay as they are. A new CHUNKING_VERSION makes the same
        # ingestion chunk every Markdown page again, which fills in the sections.
        if not self._missing_columns():
            return
        with self._connection:
            # Another program may be doing the same, so look again once nobody else can write.
            self._connection.execute("BEGIN IMMEDIATE")
            for name in self._missing_columns():
                # Both parts come from the constant above, never from outside.
                self._connection.execute(
                    f"ALTER TABLE chunks ADD COLUMN {name} {_ADDED_COLUMNS[name]}"
                )

    def _missing_columns(self) -> list[str]:
        present = {row[1] for row in self._connection.execute("PRAGMA table_info(chunks)")}
        return [name for name in _ADDED_COLUMNS if name not in present]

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

        # Reject mismatched document ownership before entering the transaction.
        mismatched = [
            chunk.chunk_id
            for chunk in chunks
            if chunk.document_id != document_id
        ]
        if mismatched:
            raise ValueError(
                "Chunk document_id does not match replacement document_id: "
                + ", ".join(sorted(mismatched))
            )

        # Reject labels outside the shared department allowlist before storage.
        unknown_departments = sorted({
            chunk.department
            for chunk in chunks
            if chunk.department not in KNOWN_DEPARTMENTS
        })
        if unknown_departments:
            raise ValueError(
                "Unknown departments: " + ", ".join(unknown_departments)
            )

        # A fingerprint must describe one department and a real checksum.
        if checksum is not None:
            if not isinstance(checksum, str) or not checksum:
                raise ValueError("Checksum must be a non-empty string")
            if len({chunk.department for chunk in chunks}) != 1:
                raise ValueError("A fingerprint requires one document department")

        # Keep deletion and insertion atomic so a failed replacement preserves old chunks.
        with self._connection:
            # Remove every existing chunk belonging to the document being replaced.
            self._connection.execute(
                "DELETE FROM chunks WHERE document_id = ?",
                (document_id,),
            )
            # Prepare one parameterized row for each replacement chunk.
            rows = [
                (
                    chunk.chunk_id,
                    chunk.document_id,
                    chunk.department,
                    chunk.text,
                    chunk.title,
                    chunk.page,
                    chunk.section,
                )
                for chunk in chunks
            ]
            # Insert all replacement chunks as one database operation.
            self._connection.executemany(
                """
                INSERT INTO chunks (
                    chunk_id, document_id, department, text, title, page, section
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            # Clear stale metadata even when a caller replaces chunks without a checksum.
            self._connection.execute(
                "DELETE FROM documents WHERE document_id = ?", (document_id,)
            )
            if checksum is not None:
                self._connection.execute(
                    "INSERT INTO documents (document_id, checksum, department) VALUES (?, ?, ?)",
                    (document_id, checksum, chunks[0].department),
                )

    def delete_document(self, document_id: str) -> None:
        # Match replace_document's transaction so a failed deletion rolls back.
        with self._connection:
            self._connection.execute(
                "DELETE FROM chunks WHERE document_id = ?",
                (document_id,),
            )
            # A deleted document must never be treated as unchanged on the next ingest.
            self._connection.execute(
                "DELETE FROM documents WHERE document_id = ?", (document_id,)
            )

    def get_chunks(self, departments: frozenset[str]) -> list[Chunk]:
        # Reject every unknown department instead of silently dropping one value.
        unknown_departments = sorted(departments - KNOWN_DEPARTMENTS)
        if unknown_departments:
            raise ValueError(
                "Unknown departments: " + ", ".join(unknown_departments)
            )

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
        ).fetchall()
        # Column order matches Chunk fields, so unpacking preserves every stored value.
        return [Chunk(*row) for row in rows]

    def close(self) -> None:
        # Release the SQLite connection and its associated database resources.
        self._connection.close()
