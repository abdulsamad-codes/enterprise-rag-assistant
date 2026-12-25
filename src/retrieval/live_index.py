"""Keep the in-memory search index in step with the chunk store while serving (FR-15)."""

import logging
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock, Thread

from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.ingestion.departments import department_for
from src.retrieval.bm25 import BM25Index
from src.retrieval.embeddings import EmbeddingModel
from src.retrieval.hybrid import HybridIndex

# The server's own output, not the audit log. Python prints warnings even if nobody sets it up.
_output = logging.getLogger(__name__)

# What the administrator is told when one of these numbers changes. They never say which pages:
# page names can be confidential.
WRONG_LABELS = (
    "%d stored document(s) with an outdated department label. Such a document is hidden from "
    "everyone until the ingest command has finished."
)
NO_VECTORS = (
    "%d stored document(s) without current vectors. Such a document is found only by its words "
    "until the ingest command has finished."
)

# Seconds a loaded copy may answer after it was last known to match the store. FR-15 allows
# 60 from the change to the last answer using old content; the rest is for that answer,
# which is limited to 10 seconds (NFR-01).
MAX_STALE = 50.0

# Seconds between background attempts, so a long ingestion does not cause back-to-back
# rebuilds and a broken store is not retried on every request.
RETRY_PAUSE = 5.0

# Two writes can share one file time. A copy loaded this soon after a write is loaded again.
SETTLE = 2.0

# Seconds a request may wait for another request's load before giving up.
WAIT_LIMIT = 8.0


class IndexUnavailable(Exception):
    """No copy of the store is recent enough to answer from."""


def _label_is_current(document_id: str, department: str) -> bool:
    """Whether a stored label is still what the path rules say.

    Ingestion checks this too, but the rules can change afterwards. Until the next ingestion
    a page moved from general to finance would stay readable by everyone.
    """
    try:
        return department_for(document_id) == department
    except ValueError:
        return False  # The rules no longer cover this page, or now exclude it.


def without_wrong_labels(stored: list[Chunk]) -> tuple[list[Chunk], int]:
    """Leave out each document with an outdated label, and return how many there were.

    Everything that searches the store must go through this, or it would show pages that the
    service hides.
    """
    # Checked per label and not per chunk: a document has many chunks.
    labels = {(chunk.document_id, chunk.department) for chunk in stored}
    wrong = {label for label in labels if not _label_is_current(*label)}
    # Hidden from every role. Which of the two labels is newer cannot be known here.
    kept = [chunk for chunk in stored if (chunk.document_id, chunk.department) not in wrong]
    return kept, len({document_id for document_id, _ in wrong})


def read_store(store: ChunkStore, model: EmbeddingModel | None) -> tuple[list[Chunk], dict]:
    """Return all chunks, and with a model also their current vectors by chunk ID."""
    if model is None:
        return store.get_chunks(KNOWN_DEPARTMENTS), {}
    return store.get_chunks_and_vectors(KNOWN_DEPARTMENTS, model.version)


def build_index(
    chunks: list[Chunk], vectors: dict, model: EmbeddingModel | None
) -> tuple[BM25Index | HybridIndex, int]:
    """Return the index, and how many documents cannot be found by meaning."""
    if model is None:
        return BM25Index(chunks), 0
    without = {chunk.document_id for chunk in chunks if chunk.chunk_id not in vectors}
    return HybridIndex(chunks, vectors, model), len(without)


@dataclass(frozen=True)
class _Snapshot:
    # Replaced as a whole and never edited, so a request cannot see half of an update.
    index: BM25Index | HybridIndex
    by_id: dict[str, Chunk]
    fingerprint: tuple
    settled: bool


class LiveIndex:
    """Serve one index, rebuilt whenever the database file changes.

    A changed store is reloaded in the background while the old copy answers, but only
    until MAX_STALE. After that a request waits for the reload, and fails if there is none:
    an old copy may contain a page that has since been withdrawn.
    """

    def __init__(
        self,
        database,
        *,
        clock=time.monotonic,
        model: Callable[[], EmbeddingModel | None] = lambda: None,
    ) -> None:
        self._database = Path(database)
        # Called for each load, so it must return the same model every time.
        self._model = model
        self._clock = clock
        # Guards the fields below. Held only for moments, never during a load.
        self._state = Lock()
        self._snapshot: _Snapshot | None = None
        self._confirmed = float("-inf")
        self._finished = float("-inf")
        self._failed = float("-inf")
        self._counts = {WRONG_LABELS: 0, NO_VECTORS: 0}
        # Held for a whole load, so there is only ever one at a time.
        self._refreshing = Lock()

    def get(self) -> tuple[BM25Index | HybridIndex, dict[str, Chunk]]:
        """Return the index and its chunks by ID, or raise IndexUnavailable."""
        # Read the clock before the file, so the copy is never dated later than it was seen.
        now = self._clock()
        try:
            seen = self._fingerprint()
        except OSError:
            seen = None

        with self._state:
            snapshot = self._snapshot
            current = snapshot is not None and seen == snapshot.fingerprint and snapshot.settled
            if current:
                self._confirmed = max(self._confirmed, now)
            usable = snapshot is not None and now - self._confirmed < MAX_STALE

        if not usable:
            snapshot = self._load_now(now)
        elif not current and seen is not None:
            self._load_in_background(now)
        return snapshot.index, snapshot.by_id

    @property
    def mislabelled(self) -> int:
        """How many documents the last load hid because their label is out of date."""
        with self._state:
            return self._counts[WRONG_LABELS]

    @property
    def without_vectors(self) -> int:
        """How many documents the last copy finds only by their words. 0 without a model."""
        with self._state:
            return self._counts[NO_VECTORS]

    def _report(self, message: str, count: int) -> None:
        """Keep the count, and tell the administrator when it changes while serving."""
        with self._state:
            # Before the first copy the service is still starting, and any number but 0 stops
            # it with an error of its own. A repeated number is not news.
            changed = self._snapshot is not None and count != self._counts[message]
        if changed:
            # Outside the lock, because writing can be slow and requests need the lock. Before
            # the number is kept, so whoever reads the new number finds the line already there.
            # Only one load runs at a time, so nothing else changes the number in between.
            _output.warning(message, count)
        with self._state:
            self._counts[message] = count

    def _fingerprint(self) -> tuple:
        # Only file details, never the contents: on Linux, opening and closing the file here
        # would silently drop the locks SQLite holds on it elsewhere in this process.
        files = [os.stat(self._database)]
        try:
            # In WAL mode, SQLite writes changes here and can leave the database file untouched.
            # We never choose that mode, but a backup program can, and the file remembers it.
            files.append(os.stat(f"{self._database}-wal"))
        except FileNotFoundError:
            pass
        return tuple((f.st_ino, f.st_size, f.st_mtime_ns, f.st_ctime_ns) for f in files)

    def _load_now(self, asked: float) -> _Snapshot:
        if not self._refreshing.acquire(timeout=WAIT_LIMIT):
            raise IndexUnavailable("Index unavailable")
        try:
            with self._state:
                # Another request may have finished the work while this one waited.
                if self._snapshot is not None and asked - self._confirmed < MAX_STALE:
                    return self._snapshot
                # Share its failure too, or each waiting request would repeat a slow one.
                if self._failed >= asked:
                    raise IndexUnavailable("Index unavailable")
            return self._load()
        finally:
            self._refreshing.release()

    def _load_in_background(self, now: float) -> None:
        with self._state:
            if now - self._finished < RETRY_PAUSE:
                return
        if not self._refreshing.acquire(blocking=False):
            return  # A load is already running.

        def work() -> None:
            try:
                self._load()
            except IndexUnavailable:
                pass  # The old copy answers until MAX_STALE, and a later request retries.
            finally:
                self._refreshing.release()

        try:
            Thread(target=work, name="index-refresh", daemon=True).start()
        except RuntimeError:
            self._refreshing.release()

    def _load(self) -> _Snapshot:
        """Load the store and swap the new copy in. The caller holds _refreshing."""
        begun = self._clock()
        try:
            # Taken before reading, so a write during the load shows up as a change next time.
            fingerprint = self._fingerprint()
            settled = all(
                abs(time.time() - changed / 1e9) > SETTLE for _, _, changed, _ in fingerprint
            )
            model = self._model()
            store = ChunkStore(str(self._database), must_exist=True)
            try:
                stored, vectors = read_store(store, model)
            finally:
                store.close()
            corpus, mislabelled = without_wrong_labels(stored)
            # Before the check below: if every page has a wrong label, this is the only reason given.
            self._report(WRONG_LABELS, mislabelled)
            if not corpus:
                raise ValueError("Index is empty")
            # Every role shares one index, so scores do not depend on who is asking.
            index, without = build_index(corpus, vectors, model)
            self._report(NO_VECTORS, without)
            snapshot = _Snapshot(
                index,
                {chunk.chunk_id: chunk for chunk in corpus},
                fingerprint,
                settled,
            )
        except (OSError, sqlite3.Error, ValueError):
            with self._state:
                self._failed = self._clock()
            # Driver messages can quote the path, so none of them is passed on.
            raise IndexUnavailable("Index unavailable") from None
        else:
            with self._state:
                self._snapshot = snapshot
                self._confirmed = begun
            return snapshot
        finally:
            with self._state:
                self._finished = self._clock()
