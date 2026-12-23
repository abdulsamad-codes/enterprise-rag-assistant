"""The fast keyword search must return exactly what the simple method returned (NFR-13)."""

import copy
import math
import os
import random
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval import bm25
from src.retrieval.bm25 import BM25Index
from src.retrieval.tokenizer import tokenize, word_form

DEPARTMENTS = sorted(KNOWN_DEPARTMENTS)


def _terms(text):
    return [word_form(word) for word in tokenize(text)]


def _chunk_terms(chunk):
    return _terms(chunk.title or "") + _terms(chunk.text)


class ReferenceIndex:
    """The original method: score every chunk in full, mask, sort, then cut.

    Kept slow and obvious on purpose. It differs from the original in two ways. Terms are
    added in sorted order: the original looped over a set, whose order changes between
    runs, so its last digits did too. And it follows the newer rules: the page title is
    searched with the text, and words are compared by their form.
    """

    def __init__(self, chunks, k1=1.5, b=0.75):
        self.k1, self.b = k1, b
        self.counts = {c.chunk_id: Counter(_chunk_terms(c)) for c in chunks}
        self.lengths = {c.chunk_id: len(_chunk_terms(c)) for c in chunks}
        self.departments = {c.chunk_id: c.department for c in chunks}
        self.n = len(chunks)
        self.avg_len = sum(self.lengths.values()) / self.n if self.n else 0.0
        self.df = Counter(term for counts in self.counts.values() for term in counts)

    def score(self, query, chunk_id):
        counts = self.counts[chunk_id]
        ratio = self.lengths[chunk_id] / self.avg_len if self.avg_len else 0.0
        total = 0.0
        for term in sorted(set(_terms(query))):
            tf = counts[term]
            if tf == 0:
                continue
            df = self.df[term]
            idf = math.log(1 + (self.n - df + 0.5) / (df + 0.5))
            denominator = tf + self.k1 * (1 - self.b + self.b * ratio)
            total += idf * tf * (self.k1 + 1) / denominator
        return total

    def search(self, query, departments, k=20):
        scored = [(chunk_id, self.score(query, chunk_id)) for chunk_id in self.counts]
        allowed = [
            (chunk_id, score)
            for chunk_id, score in scored
            if self.departments[chunk_id] in departments and score > 0
        ]
        allowed.sort(key=lambda result: (-result[1], result[0]))
        return allowed[:k]


# Real words with endings, so forms are joined, and two codes that must stay as they are.
INFLECTED = "plan plans planning policy policies police approved approves sox 401k".split()


def _corpus(rng: random.Random) -> list[Chunk]:
    # Few words and short chunks, so equal scores are common. Some chunks are empty, and
    # some repeat another chunk's text exactly.
    words = [f"w{number}" for number in range(rng.choice([2, 5, 30]))]
    words += rng.sample(INFLECTED, rng.choice([0, 3, len(INFLECTED)]))
    titles = [None, "", "Planning Policies", " ".join(rng.choices(words, k=3))]
    texts: list[str] = []
    for _ in range(rng.randint(1, 60)):
        if texts and rng.random() < 0.3:
            texts.append(rng.choice(texts))
        else:
            texts.append(" ".join(rng.choices(words, k=rng.randint(0, 12))))
    # Shuffled numbers, so loading order and ID order differ.
    numbers = rng.sample(range(1000), len(texts))
    return [
        Chunk(
            f"page.md#{number:03d}",
            "page.md",
            rng.choice(DEPARTMENTS),
            text,
            rng.choice(titles),
        )
        for number, text in zip(numbers, texts)
    ]


def _question(rng: random.Random) -> str:
    # w30 to w34 are in no chunk. Repeats, capitals and punctuation are all included.
    words = [
        rng.choice(INFLECTED) if rng.random() < 0.3 else f"w{rng.randrange(35)}"
        for _ in range(rng.randint(0, 15))
    ]
    return " ".join(rng.choice([word, word.upper(), f"{word}?"]) for word in words)


@pytest.mark.parametrize("seed", range(60))
def test_results_scores_and_order_match_the_simple_method_exactly(seed):
    rng = random.Random(seed)
    chunks = _corpus(rng)
    settings = {"k1": rng.choice([0, 1.2, 1.5]), "b": rng.choice([0, 0.75, 1])}
    fast, simple = BM25Index(chunks, **settings), ReferenceIndex(chunks, **settings)

    for _ in range(10):
        question = _question(rng)
        allowed = frozenset(rng.sample(DEPARTMENTS, rng.randint(0, len(DEPARTMENTS))))
        k = rng.choice([1, 2, 5, 20, 1000])

        # Compared with ==, not approx: a change in the last digit can reorder results.
        assert fast.search(question, allowed, k) == simple.search(question, allowed, k)
        for chunk in chunks:
            assert fast.score(question, chunk.chunk_id) == simple.score(
                question, chunk.chunk_id
            )


def test_the_generated_corpora_really_contain_ties_at_the_cut():
    # Without these, the comparison above would not exercise the tie-break.
    ties = 0
    for seed in range(60):
        rng = random.Random(seed)
        simple = ReferenceIndex(_corpus(rng))
        ranked = simple.search("w0 w1", KNOWN_DEPARTMENTS, 1000)
        ties += len(ranked) > 5 and ranked[4][1] == ranked[5][1]

    assert ties >= 5


def test_order_of_the_words_in_a_question_does_not_change_a_single_digit():
    rng = random.Random(1)
    chunks = [
        Chunk(
            f"{n:03d}",
            "page.md",
            "general",
            " ".join(f"w{rng.randrange(40)}" for _ in range(30)),
        )
        for n in range(80)
    ]
    index = BM25Index(chunks)
    words = [f"w{number}" for number in range(40)]
    expected = index.search(" ".join(words), KNOWN_DEPARTMENTS, 80)

    for _ in range(10):
        rng.shuffle(words)
        assert index.search(" ".join(words), KNOWN_DEPARTMENTS, 80) == expected


def test_two_runs_of_the_program_give_identical_scores():
    # Python orders a set of words differently in each process, so this needs new processes.
    script = (
        "import random\n"
        "from src.ingestion.chunking import Chunk\n"
        "from src.retrieval.bm25 import BM25Index\n"
        "rng = random.Random(1)\n"
        "text = lambda: ' '.join(f'w{rng.randrange(40)}' for _ in range(30))\n"
        "index = BM25Index([Chunk(f'{n:03d}', 'p', 'general', text()) for n in range(80)])\n"
        "words = ' '.join(f'w{n}' for n in range(40))\n"
        "print(index.search(words, frozenset({'general'}), 80))\n"
    )
    # Started together, so the test takes one process's time and not three.
    runs = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=Path(__file__).parents[1],
            env={**os.environ, "PYTHONHASHSEED": seed},
            stdout=subprocess.PIPE,
            text=True,
        )
        for seed in ("1", "2", "3")
    ]
    outputs = [run.communicate(timeout=60)[0] for run in runs]

    assert [run.returncode for run in runs] == [0, 0, 0]
    assert "w" not in outputs[0] and len(outputs[0]) > 100
    assert outputs[0] == outputs[1] == outputs[2]


def test_the_question_is_split_into_words_once(monkeypatch):
    index = BM25Index(
        [Chunk(str(n), "p", "general", "leave policy") for n in range(50)]
    )
    calls = []

    def counting(text):
        calls.append(text)
        return tokenize(text)

    monkeypatch.setattr(bm25, "tokenize", counting)
    index.search("leave policy", KNOWN_DEPARTMENTS)

    assert calls == ["leave policy"]


def test_chunks_without_a_matching_word_are_not_examined():
    class CountingDepartments(frozenset):
        checks = 0

        def __contains__(self, item):
            type(self).checks += 1
            return super().__contains__(item)

    chunks = [Chunk(str(n), "p", "general", "expense report") for n in range(200)]
    chunks.append(Chunk("match", "p", "general", "leave policy"))

    # Counting work instead of time, because a timing check fails at random on slow machines.
    results = BM25Index(chunks).search("leave", CountingDepartments({"general"}))

    assert [chunk_id for chunk_id, _ in results] == ["match"]
    assert CountingDepartments.checks == 1


def test_hidden_chunks_never_appear_and_never_take_a_place():
    hidden = [
        Chunk(f"a{n:02d}", "p", "finance", "budget budget budget") for n in range(50)
    ]
    visible = [
        Chunk(f"b{n}", "p", "general", "budget for the office move") for n in range(3)
    ]
    index = BM25Index(hidden + visible)

    results = index.search("budget", frozenset({"general"}), k=3)

    # All 50 hidden chunks score higher and sort first, yet all three places are visible.
    assert index.score("budget", "a00") > index.score("budget", "b0")
    assert [chunk_id for chunk_id, _ in results] == ["b0", "b1", "b2"]


def test_searching_does_not_modify_the_index():
    index = BM25Index(_corpus(random.Random(3)))
    before = copy.deepcopy(vars(index))

    index.search("w0 w1 neverseen", KNOWN_DEPARTMENTS)
    index.score(
        "w0 neverseen", next(iter(ReferenceIndex(_corpus(random.Random(3))).counts))
    )

    # Every request thread shares one index, so even a harmless-looking cache is a risk.
    assert vars(index) == before


def test_many_threads_get_the_same_answers_as_one():
    rng = random.Random(4)
    index = BM25Index(_corpus(rng))
    jobs = [
        (_question(rng), frozenset(rng.sample(DEPARTMENTS, rng.randint(1, 5))))
        for _ in range(300)
    ]
    expected = [index.search(*job) for job in jobs]

    with ThreadPoolExecutor(10) as pool:
        actual = list(pool.map(lambda job: index.search(*job), jobs))

    assert actual == expected


def test_an_index_of_only_empty_chunks_can_be_built_and_searched():
    # The average length is zero here, so dividing by it would stop the service starting.
    index = BM25Index([Chunk("a", "p", "general", ""), Chunk("b", "p", "general", "?!")])

    assert index.search("leave", KNOWN_DEPARTMENTS) == []
    assert index.score("leave", "a") == 0.0
