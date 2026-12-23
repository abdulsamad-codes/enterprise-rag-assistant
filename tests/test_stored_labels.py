"""A stored label the current path rules disagree with must not decide who can read a page.

Each chunk keeps the department it was ingested with. If the rules change and nobody ingests
again, a page moved from general to finance would stay readable by everyone (FR-05, FR-25).
"""

import os
import time

import pytest

from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval.live_index import MAX_STALE, RETRY_PAUSE, IndexUnavailable, LiveIndex


def put(path, document_id, department):
    store = ChunkStore(str(path))
    try:
        store.replace_document(
            document_id, [Chunk(f"{document_id}#000", document_id, department, "holiday policy")]
        )
    finally:
        store.close()


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "chunks.db"
    put(database, "company/a.md", "general")
    return database


@pytest.mark.parametrize(
    ("document_id", "label"),
    [
        ("finance/b.md", "general"),
        # Hidden in this direction too: the rules disagree, and which is newer is unknown.
        ("company/b.md", "finance"),
        ("unmapped/b.md", "general"),
        ("finance/readmes/b.md", "finance"),
    ],
    ids=["too open", "too strict", "no rule", "excluded"],
)
def test_a_document_with_a_wrong_label_is_never_served(path, document_id, label):
    put(path, document_id, label)

    index, by_id = LiveIndex(path).get()

    assert set(by_id) == {"company/a.md#000"}
    # Every department at once, so it is gone and not only hidden from some roles.
    found = [chunk_id for chunk_id, _ in index.search("holiday", KNOWN_DEPARTMENTS)]
    assert found == ["company/a.md#000"]


def test_a_wrong_label_that_arrives_while_running_does_not_stop_other_answers(path):
    clock = [1000.0]
    past = time.time() - 3600
    os.utime(path, (past, past))
    live = LiveIndex(path, clock=lambda: clock[0])
    live.get()

    # For example, an ingestion started without this installation's access file.
    put(path, "finance/b.md", "general")
    put(path, "company/c.md", "general")
    clock[0] += RETRY_PAUSE

    expected = {"company/a.md#000", "company/c.md#000"}
    deadline = time.monotonic() + 5
    while set(live.get()[1]) != expected and time.monotonic() < deadline:
        time.sleep(0.01)
    assert set(live.get()[1]) == expected


def test_a_store_with_only_wrong_labels_serves_nothing(tmp_path):
    database = tmp_path / "chunks.db"
    put(database, "finance/b.md", "general")

    with pytest.raises(IndexUnavailable):
        LiveIndex(database).get()


def test_the_count_of_wrong_labels_describes_the_last_load_only(path):
    clock = [1000.0]
    live = LiveIndex(path, clock=lambda: clock[0])
    put(path, "finance/b.md", "general")
    live.get()
    assert live.mislabelled == 1

    put(path, "finance/c.md", "general")
    # Old enough that the next request loads the store itself instead of in the background.
    clock[0] += MAX_STALE
    live.get()
    assert live.mislabelled == 2
