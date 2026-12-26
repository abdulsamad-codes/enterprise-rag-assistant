"""A changed document must not cost a rebuild of the whole index (FR-15, NFR-01).

No test here measures time: that would fail at random on a slow computer. They count the texts
that are split into words, compare objects, or hold a load at a gate until the test opens it.
"""

import copy
import os
import pickle
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval import bm25, live_index
from src.retrieval.bm25 import BM25Index
from src.retrieval.live_index import MAX_STALE, IndexUnavailable, LiveIndex

DEPARTMENTS = sorted(KNOWN_DEPARTMENTS)
FOLDERS = {"company": "general", "finance": "finance", "hiring": "people"}


def page(document_id, texts, department="general", title=None):
    return [
        Chunk(f"{document_id}#{number:03d}", document_id, department, text, title)
        for number, text in enumerate(texts)
    ]


def flat(pages):
    return [chunk for chunks in pages.values() for chunk in chunks]


def assert_same_answers(index, chunks, rng, words):
    """Compared with ==, not approx: a change in the last digit can reorder results."""
    full = BM25Index(chunks)
    for _ in range(6):
        question = " ".join(rng.choices(words, k=rng.randint(0, 8)))
        allowed = frozenset(rng.sample(DEPARTMENTS, rng.randint(0, len(DEPARTMENTS))))
        k = rng.choice([1, 3, 20])
        assert index.search(question, allowed, k) == full.search(question, allowed, k)
    # Everything that matches, so a leftover of a removed chunk cannot hide below the cut.
    everything = " ".join(words)
    assert index.search(everything, KNOWN_DEPARTMENTS, 1000) == full.search(
        everything, KNOWN_DEPARTMENTS, 1000
    )


def count_texts(monkeypatch):
    texts = []
    real = bm25.tokenize

    def counting(text):
        texts.append(text)
        return real(text)

    monkeypatch.setattr(bm25, "tokenize", counting)
    return texts


# --- BM25Index.updated(removed, added) -------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_an_updated_index_answers_exactly_like_a_new_one(seed):
    rng = random.Random(seed)
    # Few words, so equal scores are common, and three words that share a form.
    words = [f"w{number}" for number in range(rng.choice([2, 5, 30]))]
    words += ["plans", "planning", "policy"]

    def make(document_id):
        # Each chunk has a department of its own, some are empty, and pages change length.
        return [
            Chunk(
                f"{document_id}#{number:03d}",
                document_id,
                rng.choice(DEPARTMENTS),
                " ".join(rng.choices(words, k=rng.randint(0, 12))),
                rng.choice([None, "", "Planning w1"]),
            )
            for number in range(rng.randint(1, 5))
        ]

    pages = {f"p{number}": make(f"p{number}") for number in range(rng.randint(1, 12))}
    index = BM25Index(flat(pages))
    for _ in range(8):  # One after another, because an error could build up slowly.
        removed, added = [], []
        for document_id in rng.sample([f"p{number}" for number in range(14)], 3):
            removed += pages.pop(document_id, [])
            if rng.random() < 0.7:
                pages[document_id] = make(document_id)
                added += pages[document_id]
        index = index.updated(removed, added)
        assert_same_answers(index, flat(pages), rng, words)
        for chunk in flat(pages):
            assert index.score("w0 plans", chunk.chunk_id) == BM25Index(flat(pages)).score(
                "w0 plans", chunk.chunk_id
            )


def test_an_update_leaves_the_old_index_as_it_was():
    # Questions still use the old copy while the new one is made.
    old_page = page("a", ["leave policy", "travel policy"])
    index = BM25Index(old_page + page("b", ["budget policy"]))
    before = copy.deepcopy(vars(index))

    # "budget" is only in the page that stays, so nothing but the new text touches that word.
    index.updated(old_page, page("a", ["leave rules", "policy policy", "new words", "budget"]))

    assert vars(index) == before


def test_an_update_reads_only_the_changed_texts(monkeypatch):
    changed = page("changed", ["old words"])
    index = BM25Index(page("same", [f"policy {n}" for n in range(300)]) + changed)
    texts = count_texts(monkeypatch)

    index.updated(changed, page("changed", ["new words"]))

    assert "new words" in texts
    assert not [text for text in texts if text.startswith("policy")]


def test_a_page_moved_to_a_hidden_department_disappears_and_takes_no_place():
    moved = page("moved", ["budget budget budget"] * 5)
    index = BM25Index(moved + page("open", ["the budget for the office move"]))
    general = frozenset({"general"})
    assert index.search("budget", general, 1)[0][0].startswith("moved")

    index = index.updated(moved, page("moved", ["budget budget budget"] * 5, "finance"))

    # The hidden chunks still score higher, yet the only place goes to the readable one.
    assert index.score("budget", "moved#000") > index.score("budget", "open#000")
    assert [chunk_id for chunk_id, _ in index.search("budget", general, 1)] == ["open#000"]
    assert len(index.search("budget", frozenset({"finance"}), 10)) == 5


def test_a_removed_chunk_is_gone_completely():
    removed = page("gone", ["severance zebra"])
    index = BM25Index(removed + page("kept", ["leave policy"])).updated(removed, [])

    assert index.search("severance zebra", KNOWN_DEPARTMENTS) == []
    with pytest.raises(KeyError):
        index.score("zebra", "gone#000")
    # Its words and its name must not stay in memory either: the page may have been withdrawn.
    assert b"zebra" not in pickle.dumps(index)
    assert b"gone" not in pickle.dumps(index)


def test_every_chunk_can_be_removed_and_added_again():
    chunks = page("a", ["leave policy", "travel policy"])
    empty = BM25Index(chunks).updated(chunks, [])

    assert empty.search("policy", KNOWN_DEPARTMENTS) == []
    again = empty.updated([], chunks)
    assert again.search("policy", KNOWN_DEPARTMENTS) == BM25Index(chunks).search(
        "policy", KNOWN_DEPARTMENTS
    )


def test_an_impossible_update_is_refused():
    chunks = page("a", ["leave policy"])
    index = BM25Index(chunks)

    with pytest.raises(ValueError, match="Duplicate chunk_id"):
        index.updated([], chunks)
    # Removing what is not there means that the caller compares with the wrong copy.
    with pytest.raises(ValueError, match="b#000"):
        index.updated(page("b", ["leave policy"]), [])


def fail_on(monkeypatch, text, times):
    """Make reading this text fail so many times. Returns the failures still to come."""
    left = [None] * times
    real = bm25.tokenize

    def failing(asked):
        if asked == text and left:
            left.pop()
            raise ValueError("private-page.md is broken")
        return real(asked)

    monkeypatch.setattr(bm25, "tokenize", failing)
    return left


def test_an_update_that_fails_half_way_changes_nothing(monkeypatch):
    old_page, new_page = page("a", ["leave policy"]), page("a", ["good text", "bad text"])
    index = BM25Index(old_page + page("b", ["budget policy"]))
    before = copy.deepcopy(vars(index))
    fail_on(monkeypatch, "bad text", 1)

    with pytest.raises(ValueError):
        index.updated(old_page, new_page)

    assert vars(index) == before
    again = index.updated(old_page, new_page)
    assert_same_answers(again, new_page + page("b", ["budget policy"]), random.Random(1), ["policy", "text"])


def test_many_updates_do_not_make_the_index_grow():
    kept = page("kept", [f"policy number{n}" for n in range(50)])
    chunks = page("a", ["first text", "second text"])
    index = BM25Index(kept + chunks)
    for number in range(300):
        new = page("a", [f"text{number} again", "second text"])
        index = index.updated(chunks, new)
        chunks = new

    # The service runs for months. A little room is allowed, but nothing per update.
    assert len(pickle.dumps(index)) < 1.2 * len(pickle.dumps(BM25Index(kept + chunks)))


# --- LiveIndex -------------------------------------------------------------------------------


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def write(path, document_id, chunks, checksum=None):
    store = ChunkStore(str(path))
    try:
        if chunks:
            store.replace_document(document_id, chunks, checksum=checksum)
        else:
            store.delete_document(document_id)
    finally:
        store.close()


@pytest.fixture
def stored(tmp_path):
    path = tmp_path / "chunks.db"
    for number in range(40):
        name = f"company/p{number:02d}.md"
        write(path, name, page(name, [f"policy{number} text", "second part"]), "1")
    past = time.time() - 3600
    os.utime(path, (past, past))  # Old, so that only a real change causes a load.
    return path


@pytest.fixture
def live(stored):
    clock = Clock()
    index = LiveIndex(stored, clock=clock)
    index.get()
    index.clock = clock
    return index


def reload(live):
    """Let the copy become too old, so that the next question waits for the new one."""
    live.clock.now += MAX_STALE
    return live.get()


def test_one_changed_page_does_not_read_the_others_again(live, stored, monkeypatch):
    texts = count_texts(monkeypatch)
    write(stored, "company/p07.md", page("company/p07.md", ["zebra text"]), "2")

    index, by_id = reload(live)

    assert [found for found, _ in index.search("zebra", KNOWN_DEPARTMENTS)] == ["company/p07.md#000"]
    assert "company/p07.md#001" not in by_id
    assert "zebra text" in texts
    assert not [text for text in texts if text.startswith("policy") and text != "policy7 text"]


def test_unchanged_chunks_are_not_held_in_memory_twice(live, stored):
    _, before = live.get()
    write(stored, "company/p07.md", page("company/p07.md", ["zebra text"]), "2")

    _, after = reload(live)

    # Both copies exist while questions still use the old one, so they must share the texts.
    assert all(
        chunk is before[key] for key, chunk in after.items() if chunk.document_id != "company/p07.md"
    )


def test_a_change_of_most_pages_reads_each_text_once(live, stored, monkeypatch):
    # An update also reads the removed texts. After a new CHUNKING_VERSION that is every page,
    # and a new index is then cheaper.
    for number in range(40):
        name = f"company/p{number:02d}.md"
        write(stored, name, page(name, [f"other{number} text", "last part"]), "2")
    texts = count_texts(monkeypatch)

    index, _ = reload(live)

    assert index.search("other3", KNOWN_DEPARTMENTS)
    assert not [text for text in texts if text.startswith("policy")]


@pytest.mark.parametrize("pages, updated", [(4, True), (5, False)])
def test_a_full_build_starts_above_a_tenth_of_the_chunks(live, stored, monkeypatch, pages, updated):
    # 4 of the 40 pages are exactly a tenth. A replaced chunk counts once, not as two changes.
    for number in range(pages):
        name = f"company/p{number:02d}.md"
        write(stored, name, page(name, ["zebra text", "last part"]), "2")
    texts = count_texts(monkeypatch)

    index, _ = reload(live)

    assert len(index.search("zebra", KNOWN_DEPARTMENTS)) == pages
    assert ("policy30 text" not in texts) is updated


@pytest.mark.parametrize("seed", range(10))
def test_the_service_always_answers_like_a_new_index(live, stored, seed):
    rng = random.Random(seed)
    words = ["zebra", "policy", "text", "second", "part"]
    pages = {}
    for chunk in live.get()[1].values():
        pages.setdefault(chunk.document_id, []).append(chunk)
    for _ in range(4):
        for _ in range(rng.randint(1, 3)):
            folder = rng.choice(list(FOLDERS))
            name = f"{folder}/p{rng.randrange(40):02d}.md"
            texts = [" ".join(rng.choices(words, k=4)) for _ in range(rng.randint(0, 3))]
            chunks = page(name, texts, FOLDERS[folder], rng.choice([None, "Zebra"]))
            # Always the same checksum, or none: the stored text decides and not its label.
            write(stored, name, chunks, rng.choice([None, "1"]))
            pages.pop(name, None)
            if chunks:
                pages[name] = chunks

        index, by_id = reload(live)

        assert by_id == {chunk.chunk_id: chunk for chunk in flat(pages)}
        assert_same_answers(index, flat(pages), rng, words)


def test_a_page_whose_label_becomes_wrong_and_right_again(live, stored):
    name = "company/p07.md"
    both = frozenset({"general", "finance"})
    write(stored, name, page(name, ["zebra text"], "finance"), "2")
    index, by_id = reload(live)
    assert index.search("zebra", both) == [] and f"{name}#000" not in by_id
    assert live.mislabelled == 1

    write(stored, name, page(name, ["zebra text"]), "3")
    index, by_id = reload(live)
    assert index.search("zebra", both) and f"{name}#000" in by_id
    assert live.mislabelled == 0


def test_a_page_moved_to_another_department_leaves_its_old_readers(live, stored):
    write(stored, "company/p07.md", [])
    write(stored, "finance/p07.md", page("finance/p07.md", ["policy7 text"], "finance"), "1")

    index, by_id = reload(live)

    assert index.search("policy7", frozenset({"general"})) == []
    assert [found for found, _ in index.search("policy7", frozenset({"finance"}))] == [
        "finance/p07.md#000"
    ]
    assert "company/p07.md#000" not in by_id


def test_a_failed_update_is_replaced_by_a_full_build(live, stored, monkeypatch, caplog):
    old = live.get()[0]
    before = copy.deepcopy(vars(old))
    write(stored, "company/p07.md", page("company/p07.md", ["zebra text"]), "2")
    left = fail_on(monkeypatch, "zebra text", 1)

    index, _ = reload(live)

    assert not left  # The update did fail.
    assert index.search("policy7", KNOWN_DEPARTMENTS) == []
    assert index.search("zebra", KNOWN_DEPARTMENTS)
    assert vars(old) == before
    # Otherwise nobody would learn why every small change is slow. No page name, no message.
    assert "ValueError" in caplog.text
    assert "private-page" not in caplog.text and "p07" not in caplog.text


def test_when_the_full_build_fails_too_the_old_copy_does_not_answer(live, stored, monkeypatch):
    old = live.get()[0]
    before = copy.deepcopy(vars(old))
    write(stored, "company/p07.md", page("company/p07.md", ["zebra text"]), "2")
    left = fail_on(monkeypatch, "zebra text", 2)

    with pytest.raises(IndexUnavailable):
        reload(live)
    assert not left and vars(old) == before

    live.clock.now += 1
    index, by_id = live.get()
    assert index.search("policy7", KNOWN_DEPARTMENTS) == []
    assert index.search("zebra", KNOWN_DEPARTMENTS) and len(by_id) == 79


def _with_the_removed_page(index, _removed, added):
    return index.updated.original(index, [], added)


def _with_the_old_department(index, removed, added):
    wrong = [Chunk(c.chunk_id, c.document_id, "general", c.text) for c in added]
    return index.updated.original(index, removed, wrong)


@pytest.mark.parametrize("mistake", [_with_the_removed_page, _with_the_old_department])
def test_an_update_with_a_wrong_result_is_not_used(live, stored, monkeypatch, mistake):
    # No mistake of this kind is known. The check is there because it would show a page to
    # people who may no longer read it.
    original = BM25Index.updated
    mistake_made = []

    def updated(index, removed, added):
        mistake_made.append(1)
        return mistake(index, removed, added)

    updated.original = original
    monkeypatch.setattr(BM25Index, "updated", updated)
    write(stored, "company/p07.md", [])
    write(stored, "finance/p07.md", page("finance/p07.md", ["policy7 text"], "finance"), "1")

    index, _ = reload(live)

    assert mistake_made
    assert index.search("policy7", frozenset({"general"})) == []
    assert len(index.search("policy7", KNOWN_DEPARTMENTS)) == 1


# --- How long a question may wait ------------------------------------------------------------


@pytest.fixture
def gate(monkeypatch):
    """Hold every load at the moment it opens the store, until the test opens the gate."""
    class Gate:
        reached, opened = threading.Event(), threading.Event()

    real = live_index.ChunkStore

    def held(*arguments, **options):
        Gate.reached.set()
        assert Gate.opened.wait(30)
        return real(*arguments, **options)

    def close():
        Gate.reached.clear()
        Gate.opened.clear()
        monkeypatch.setattr(live_index, "ChunkStore", held)

    Gate.close = staticmethod(close)
    yield Gate
    Gate.opened.set()


def test_the_question_that_starts_a_slow_load_does_not_wait_for_all_of_it(
    live, stored, gate, monkeypatch
):
    write(stored, "company/p07.md", [])
    monkeypatch.setattr(live_index, "WAIT_LIMIT", 0.05)
    gate.close()
    live.clock.now += MAX_STALE

    with ThreadPoolExecutor(1) as pool:
        question = pool.submit(live.get)
        try:
            # Refused, and not answered from the old copy: that one still has the deleted page.
            with pytest.raises(IndexUnavailable):
                question.result(timeout=5)
        finally:
            gate.opened.set()

    # The load went on without the question, so the next one finds the new copy.
    monkeypatch.setattr(live_index, "WAIT_LIMIT", 5)
    assert "company/p07.md#000" not in live.get()[1]


def test_the_first_load_may_take_as_long_as_it_needs(stored, gate, monkeypatch):
    # The service is still starting, so nobody is waiting, and giving up would stop it.
    monkeypatch.setattr(live_index, "WAIT_LIMIT", 0.05)
    gate.close()

    with ThreadPoolExecutor(1) as pool:
        start = pool.submit(LiveIndex(stored).get)
        try:
            assert gate.reached.wait(5)
            time.sleep(0.3)  # Well past the limit. A slower computer only waits longer.
            assert not start.done()
        finally:
            gate.opened.set()
        assert len(start.result(timeout=30)[1]) == 80
