import heapq
import math
from array import array
from bisect import bisect_left
from collections import Counter

from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval.tokenizer import tokenize, word_form


def _query_terms(query: str) -> list[str]:
    # Each distinct term counts once, so repeating a word in the question, or using two
    # forms of it, does not inflate the score. Sorted because adding the same decimals in
    # another order can change the last digit, and a set's order differs between runs:
    # near-ties could swap places.
    return sorted({word_form(word) for word in tokenize(query)})


class _Forms(dict):
    """word -> its form, worked out the first time the word is looked up."""

    def __missing__(self, word: str) -> str:
        form = self[word] = word_form(word)
        return form


class BM25Index:
    """Keyword search over all chunks. Never modified once built, so threads can share it."""

    def __init__(self, chunks: list[Chunk], k1: float = 1.5, b: float = 0.75) -> None:
        # k1 caps how much repeated terms help; b sets how strongly long chunks are penalized.
        # A chunk is known by its position in these lists, which is smaller than its ID.
        self._chunk_ids: list[str] = []
        self._positions: dict[str, int] = {}
        # Kept for the department mask applied after scoring (design rule 5).
        self._departments: list[str] = []
        lengths: list[int] = []
        # term -> (positions of the chunks containing it, how often it occurs in each).
        # Arrays hold plain numbers, a fraction of the memory of a list of Python objects.
        counts: dict[str, tuple[array, array]] = {}
        # A corpus repeats few words very often, and all chunks of a page share its title, so
        # each is worked out once. Both are dropped after the build: kept, they would grow
        # with every new word asked and be shared between threads.
        forms = _Forms()
        titles: dict[str, list[str]] = {"": []}

        for position, chunk in enumerate(chunks):
            # A repeated ID would overwrite another chunk's statistics without any error.
            if chunk.chunk_id in self._positions:
                raise ValueError(f"Duplicate chunk_id: {chunk.chunk_id!r}")
            self._positions[chunk.chunk_id] = position
            self._chunk_ids.append(chunk.chunk_id)
            self._departments.append(chunk.department)
            # The title is searched as if it were the first line of every chunk of its page,
            # because a chunk often leaves out the subject that its title names.
            title = chunk.title or ""
            if title not in titles:
                titles[title] = [forms[word] for word in tokenize(title)]
            tokens = titles[title] + list(map(forms.__getitem__, tokenize(chunk.text)))
            lengths.append(len(tokens))
            for term, tf in Counter(tokens).items():
                found = counts.get(term)
                if found is None:
                    counts[term] = (array("I", (position,)), array("I", (tf,)))
                else:
                    found[0].append(position)
                    found[1].append(tf)

        # Corpus statistics come from ALL chunks, never from one role's subset, so a
        # chunk's score does not depend on who is asking.
        n = len(lengths)
        avg_len = sum(lengths) / n if n else 0.0
        # Length normalization: the same count weighs less in a longer chunk. The guard is
        # for a corpus of only empty chunks, where avg_len is zero.
        norms = [
            k1 * (1 - b + b * (length / avg_len if avg_len else 0.0)) for length in lengths
        ]

        # term -> (chunk positions in ascending order, what the term adds to each score).
        # Nothing here depends on the question, so it is worked out once, at build time.
        self._postings: dict[str, tuple[array, array]] = {}
        gain = k1 + 1
        for term, (positions, frequencies) in counts.items():
            df = len(positions)
            # The "1 +" keeps IDF positive even for a term found in most chunks.
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            weights = array(
                "d",
                [
                    idf * tf * gain / (tf + norms[position])
                    for position, tf in zip(positions, frequencies)
                ],
            )
            self._postings[term] = (positions, weights)

    def score(self, query: str, chunk_id: str) -> float:
        # Unknown IDs raise KeyError here instead of quietly scoring as zero.
        position = self._positions[chunk_id]
        total = 0.0
        for term in _query_terms(query):
            if term not in self._postings:
                continue
            positions, weights = self._postings[term]
            # Positions are ascending, so the chunk is found without reading the whole list.
            found = bisect_left(positions, position)
            if found < len(positions) and positions[found] == position:
                total += weights[found]
        return total

    def search(
        self, query: str, departments: frozenset[str], k: int = 20
    ) -> list[tuple[str, float]]:
        # A negative k would slice results off the end without any error.
        if k < 1:
            raise ValueError(f"k must be at least 1, got {k}")

        # Fail closed before doing any work: a misspelled department is an error,
        # not a silently smaller result (same rule as ChunkStore.get_chunks).
        unknown_departments = sorted(departments - KNOWN_DEPARTMENTS)
        if unknown_departments:
            raise ValueError("Unknown departments: " + ", ".join(unknown_departments))

        # Design rule 5: score every matching chunk first, whatever its department. A chunk
        # with no query term is never reached and keeps the zero it starts with ...
        totals = [0.0] * len(self._chunk_ids)
        for term in _query_terms(query):
            if term not in self._postings:
                continue
            for position, weight in zip(*self._postings[term]):
                totals[position] += weight
        # ... THEN mask departments the caller may not see. Zero scores are dropped because
        # they are not matches. An empty set allows nothing.
        # The score is negated so that the smallest pair is the best result, with chunk_id
        # breaking ties so results never depend on load order.
        allowed = [
            (-score, self._chunk_ids[position])
            for position, score in enumerate(totals)
            if score > 0 and self._departments[position] in departments
        ]
        # The top-k cut comes last, so hidden chunks cannot use up any of the k places.
        # nsmallest gives the same result as sorting everything and keeping the first k.
        return [(chunk_id, -score) for score, chunk_id in heapq.nsmallest(k, allowed)]
