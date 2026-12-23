"""The running service must follow the chunk store without a restart (FR-15)."""

import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.core.chunk_store import ChunkStore
from src.ingestion.chunking import Chunk
from src.retrieval import live_index
from src.retrieval.live_index import MAX_STALE, RETRY_PAUSE, IndexUnavailable, LiveIndex


class Clock:
    """A clock the test moves by hand, so no test waits a real minute."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def put(path, document_id, text, department="general"):
    store = ChunkStore(str(path))
    try:
        store.replace_document(
            document_id, [Chunk(f"{document_id}#000", document_id, department, text)]
        )
    finally:
        store.close()


def remove(path, document_id):
    store = ChunkStore(str(path))
    try:
        store.delete_document(document_id)
    finally:
        store.close()


def ids(live):
    return set(live.get()[1])


def wait_for(live, expected):
    """Wait for a background rebuild, which runs on a real thread."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if ids(live) == expected:
            return
        time.sleep(0.01)
    assert ids(live) == expected


def age(path):
    """Make the file look old, so only a real change can cause a rebuild."""
    past = time.time() - 3600
    os.utime(path, (past, past))


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "chunks.db"
    put(database, "company/a.md", "holiday policy")
    put(database, "company/b.md", "travel policy")
    age(database)
    return database


BOTH = {"company/a.md#000", "company/b.md#000"}


def counting_builds(monkeypatch, delay=0.0):
    builds = []
    real = live_index.BM25Index

    def build(chunks):
        builds.append(threading.current_thread())
        time.sleep(delay)
        return real(chunks)

    monkeypatch.setattr(live_index, "BM25Index", build)
    return builds


def test_a_deleted_document_disappears_without_a_restart(path):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    assert ids(live) == BOTH

    remove(path, "company/b.md")
    clock.now += RETRY_PAUSE

    wait_for(live, {"company/a.md#000"})
    assert live.get()[0].search("travel", frozenset({"general"})) == []


def test_a_document_relabelled_while_running_is_withdrawn_without_a_restart(path):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    assert live.get()[0].search("travel", frozenset({"general"}))

    # The label comes from the path rules, and a running service has read those already. A new
    # label therefore means the rules have changed: nobody sees the page until the restart.
    put(path, "company/b.md", "travel policy", department="finance")
    clock.now += RETRY_PAUSE

    deadline = time.monotonic() + 5
    while (
        live.get()[0].search("travel", frozenset({"general"}))
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    assert live.get()[0].search("travel", frozenset({"general"})) == []
    assert live.get()[0].search("travel", frozenset({"finance"})) == []


def test_a_document_moved_to_another_folder_changes_department_without_a_restart(path):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()

    remove(path, "company/b.md")
    put(path, "finance/b.md", "travel policy", department="finance")
    clock.now += RETRY_PAUSE

    wait_for(live, {"company/a.md#000", "finance/b.md#000"})
    index = live.get()[0]
    assert index.search("travel", frozenset({"general"})) == []
    assert index.search("travel", frozenset({"finance"}))


def test_an_unchanged_store_is_never_rebuilt(path, monkeypatch):
    builds = counting_builds(monkeypatch)
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    for _ in range(5):
        live.get()
        clock.now += MAX_STALE * 10

    assert len(builds) == 1


def test_a_request_is_not_held_up_by_a_rebuild(path, monkeypatch):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()
    release = threading.Event()
    real = live_index.BM25Index

    def slow(chunks):
        release.wait(5)
        return real(chunks)

    monkeypatch.setattr(live_index, "BM25Index", slow)
    remove(path, "company/b.md")
    clock.now += RETRY_PAUSE
    try:
        started = time.monotonic()
        # The old copy is still inside the allowed time, so it may answer.
        assert ids(live) == BOTH
        assert time.monotonic() - started < 2
    finally:
        release.set()
    wait_for(live, {"company/a.md#000"})


def test_a_quiet_service_never_answers_from_an_old_copy(path):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()

    remove(path, "company/b.md")
    # Nobody asked anything for a long time, so nothing noticed the change until now.
    clock.now += MAX_STALE

    assert ids(live) == {"company/a.md#000"}


def test_the_old_copy_is_refused_once_the_time_limit_passes(path):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()
    path.unlink()

    clock.now += MAX_STALE - 1
    assert ids(live) == BOTH
    clock.now += 1
    with pytest.raises(IndexUnavailable):
        live.get()


def test_asking_does_not_extend_the_time_limit(path):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()
    path.unlink()

    # Steady traffic must not keep an unconfirmed copy alive for ever.
    with pytest.raises(IndexUnavailable):
        for _ in range(int(MAX_STALE) + 1):
            live.get()
            clock.now += 1


def test_an_emptied_store_stops_serving_old_content(path):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()
    remove(path, "company/a.md")
    remove(path, "company/b.md")
    clock.now += MAX_STALE

    with pytest.raises(IndexUnavailable):
        live.get()


def test_the_service_recovers_when_the_store_returns(path):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()
    path.unlink()
    clock.now += MAX_STALE
    with pytest.raises(IndexUnavailable):
        live.get()

    put(path, "company/c.md", "new policy")
    clock.now += 1

    assert ids(live) == {"company/c.md#000"}


def test_a_failed_background_rebuild_is_tried_again(path):
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()
    good = path.read_bytes()
    path.write_bytes(b"this is not a database")
    clock.now += RETRY_PAUSE
    assert ids(live) == BOTH

    # Wait for the failed attempt to finish before repairing the file.
    assert live._refreshing.acquire(timeout=5)
    live._refreshing.release()
    path.write_bytes(good)
    remove(path, "company/b.md")
    clock.now += RETRY_PAUSE

    wait_for(live, {"company/a.md#000"})


def test_simultaneous_first_requests_build_once(path, monkeypatch):
    builds = counting_builds(monkeypatch, delay=0.2)
    live = LiveIndex(path)

    with ThreadPoolExecutor(10) as pool:
        results = list(pool.map(lambda _: ids(live), range(10)))

    assert results == [BOTH] * 10
    assert len(builds) == 1


def test_requests_waiting_on_a_failed_load_do_not_each_try_again(path, monkeypatch):
    attempts = []

    def fail(_chunks):
        attempts.append(1)
        time.sleep(0.2)
        raise ValueError("broken")

    monkeypatch.setattr(live_index, "BM25Index", fail)
    live = LiveIndex(path)
    barrier = threading.Barrier(6)

    def ask(_):
        barrier.wait()
        with pytest.raises(IndexUnavailable):
            live.get()

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(ask, range(6)))

    # Otherwise a locked database makes each waiting request pay the full wait in turn.
    assert len(attempts) == 1


def test_a_change_the_file_times_cannot_show_is_still_found(path):
    # Two writes can share one timestamp. A copy loaded right after a write is therefore
    # loaded once more, instead of being trusted for ever.
    os.utime(path)
    before = path.stat()
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    assert live.get()[1]["company/b.md#000"].text == "travel policy"

    put(path, "company/b.md", "travel POLICY")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    clock.now += RETRY_PAUSE

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if live.get()[1]["company/b.md#000"].text == "travel POLICY":
            break
        time.sleep(0.01)
    assert live.get()[1]["company/b.md#000"].text == "travel POLICY"


def test_a_missing_store_is_not_created(tmp_path):
    missing = tmp_path / "missing.db"

    with pytest.raises(IndexUnavailable):
        LiveIndex(missing).get()

    assert not missing.exists()


def test_errors_do_not_reveal_the_database_path(tmp_path):
    broken = tmp_path / "private-folder.db"
    broken.write_bytes(b"this is not a database")

    with pytest.raises(IndexUnavailable) as caught:
        LiveIndex(broken).get()

    assert "private-folder" not in str(caught.value)


def test_opening_an_existing_store_refuses_a_missing_file(tmp_path):
    missing = tmp_path / "missing.db"

    with pytest.raises(sqlite3.OperationalError):
        ChunkStore(str(missing), must_exist=True)

    assert not missing.exists()


def test_a_long_ingestion_does_not_cause_constant_rebuilds(path, monkeypatch):
    builds = counting_builds(monkeypatch)
    clock = Clock()
    live = LiveIndex(path, clock=clock)
    live.get()

    # Each write is a change, but rebuilding for every one would slow all other requests.
    clock.now += RETRY_PAUSE - 1
    for number in range(5):
        put(path, f"company/new{number}.md", "new policy")
        live.get()
        assert live._refreshing.acquire(timeout=5)
        live._refreshing.release()
    assert len(builds) == 1

    clock.now += 1
    wait_for(live, BOTH | {f"company/new{number}.md#000" for number in range(5)})
