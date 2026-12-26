"""Keep the in-memory search index in step with the chunk store while serving (FR-15)."""

import logging
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock, Thread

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

# The type of the error only: its message can quote a page name.
UPDATE_FAILED = "The search index could not be updated (%s), so it is built again in full."

# Seconds a loaded copy may answer after it was last known to match the store. FR-15 allows
# 60 from the change to the last answer using old content; the rest is for that answer,
# which is limited to 10 seconds (NFR-01).
MAX_STALE = 50.0

# Seconds between background attempts, so a long ingestion does not cause back-to-back
# rebuilds and a broken store is not retried on every request.
RETRY_PAUSE = 5.0

# Two writes can share one file time. A copy loaded this soon after a write is loaded again.
SETTLE = 2.0

# Seconds a request may wait for a load before giving up. The load goes on without it.
WAIT_LIMIT = 8.0

# If more than this share of the chunks changed, a new index is built instead of updating the old
# one. An update also has to read the removed texts, and at 10% it takes about as long.
UPDATE_LIMIT = 0.1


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


def read_store(
    store: ChunkStore, model: EmbeddingModel | None, known: Mapping[str, Chunk] | None = None
) -> tuple[list[Chunk], dict]:
    """Return all chunks, and with a model also their current vectors by chunk ID.

    Without a model, a chunk that did not change is the same object as in `known`.
    """
    if model is None and known is None:
        return store.get_chunks(KNOWN_DEPARTMENTS), {}
    if model is None:
        return store.get_chunks(KNOWN_DEPARTMENTS, known), {}
    return store.get_chunks_and_vectors(KNOWN_DEPARTMENTS, model.version)


def build_index(
    chunks: list[Chunk], vectors: dict, model: EmbeddingModel | None
) -> tuple[BM25Index | HybridIndex, int]:
    """Return the index, and how many documents cannot be found by meaning."""
    if model is None:
        return BM25Index(chunks), 0
    without = {chunk.document_id for chunk in chunks if chunk.chunk_id not in vectors}
    return HybridIndex(chunks, vectors, model), len(without)


def updated_index(
    index: BM25Index, before: Mapping[str, Chunk], now: Mapping[str, Chunk]
) -> BM25Index | None:
    """Return the index brought from the chunks before to those now, or None for a full build.

    Chunks count as unchanged only if they are the same object, as read_store returns them.
    """
    removed = [chunk for key, chunk in before.items() if now.get(key) is not chunk]
    added = [chunk for key, chunk in now.items() if before.get(key) is not chunk]
    # A replaced chunk is in both lists and counts once.
    if max(len(removed), len(added)) > UPDATE_LIMIT * len(now):
        return None
    try:
        updated = index.updated(removed, added)
        # A chunk that should be gone, or that has its old department, would be shown to people
        # who may no longer read it. This check is cheap, so it is made every time.
        if not updated.holds(now.values()):
            raise ValueError("The updated index does not hold the stored chunks")
    except Exception as error:  # Whatever went wrong, a full build does not depend on it.
        _output.warning(UPDATE_FAILED, type(error).__name__)
        return None
    return updated


@dataclass(frozen=True)
class _Snapshot:
    # Replaced as a whole and never edited, so a request cannot see half of an update.
    index: BM25Index | HybridIndex
    by_id: dict[str, Chunk]
    fingerprint: tuple
    settled: bool


class LiveIndex:
    """Serve one index, brought up to date whenever the database file changes.

    Only the changed chunks are read again, unless there are many of them, embeddings are on,
    or the update fails. Then the whole index is built again.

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
        give_up = time.monotonic() + WAIT_LIMIT
        if not self._refreshing.acquire(timeout=WAIT_LIMIT):
            raise IndexUnavailable("Index unavailable")
        handed_over = False
        try:
            with self._state:
                # Another request may have finished the work while this one waited.
                if self._snapshot is not None and asked - self._confirmed < MAX_STALE:
                    return self._snapshot
                # Share its failure too, or each waiting request would repeat a slow one.
                if self._failed >= asked:
                    raise IndexUnavailable("Index unavailable")
                first = self._snapshot is None
            if first:
                # The service is starting, so no user is waiting and it takes what it needs.
                return self._load()
            loaded: list[_Snapshot] = []
            finished = Event()
            handed_over = self._start_load(loaded, finished)
        finally:
            if not handed_over:
                self._refreshing.release()
        # In another thread, so that this request can give up while the load goes on. Never the
        # old copy here: it may contain a page that has since been withdrawn.
        if handed_over and finished.wait(max(0.0, give_up - time.monotonic())) and loaded:
            return loaded[0]
        raise IndexUnavailable("Index unavailable")

    def _load_in_background(self, now: float) -> None:
        with self._state:
            if now - self._finished < RETRY_PAUSE:
                return
        if not self._refreshing.acquire(blocking=False):
            return  # A load is already running.
        if not self._start_load([], Event()):
            self._refreshing.release()

    def _start_load(self, loaded: list[_Snapshot], finished: Event) -> bool:
        """Load in a thread of its own, which then releases _refreshing. False if none started."""

        def work() -> None:
            try:
                loaded.append(self._load())
            except IndexUnavailable:
                pass  # The old copy answers until MAX_STALE, and a later request retries.
            finally:
                self._refreshing.release()
                finished.set()

        try:
            Thread(target=work, name="index-refresh", daemon=True).start()
        except RuntimeError:
            return False
        return True

    def _load(self) -> _Snapshot:
        """Load the store and swap the new copy in. The caller holds _refreshing."""
        begun = self._clock()
        with self._state:
            old = self._snapshot
        try:
            # Taken before reading, so a write during the load shows up as a change next time.
            fingerprint = self._fingerprint()
            settled = all(
                abs(time.time() - changed / 1e9) > SETTLE for _, _, changed, _ in fingerprint
            )
            model = self._model()
            store = ChunkStore(str(self._database), must_exist=True)
            try:
                stored, vectors = read_store(store, model, old.by_id if old else None)
            finally:
                store.close()
            corpus, mislabelled = without_wrong_labels(stored)
            # Before the check below: if every page has a wrong label, this is the only reason given.
            self._report(WRONG_LABELS, mislabelled)
            if not corpus:
                raise ValueError("Index is empty")
            # Every role shares one index, so scores do not depend on who is asking.
            by_id = {chunk.chunk_id: chunk for chunk in corpus}
            index, without = None, 0
            if model is None and old is not None:
                index = updated_index(old.index, old.by_id, by_id)
            if index is None:
                index, without = build_index(corpus, vectors, model)
            self._report(NO_VECTORS, without)
            snapshot = _Snapshot(
                index,
                by_id,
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
