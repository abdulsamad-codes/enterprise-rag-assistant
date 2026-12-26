import heapq
import math
from array import array
from bisect import bisect_left
from collections import Counter
from collections.abc import Collection, Iterable
from copy import copy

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


class _Reader:
    """Gives the search terms of a chunk, and works out each word and each title only once.

    A corpus repeats few words very often, and all chunks of a page share its title. Made for
    one build and then dropped: kept, it would grow with every new word.
    """

    def __init__(self) -> None:
        self._forms = _Forms()
        self._titles: dict[str, list[str]] = {"": []}

    def __call__(self, chunk: Chunk) -> list[str]:
        # The title is searched as if it were the first line of every chunk of its page,
        # because a chunk often leaves out the subject that its title names.
        title = chunk.title or ""
        if title not in self._titles:
            self._titles[title] = [self._forms[word] for word in tokenize(title)]
        return self._titles[title] + list(map(self._forms.__getitem__, tokenize(chunk.text)))


class BM25Index:
    """Keyword search over all chunks. Never modified once built, so threads can share it."""

    def __init__(self, chunks: Iterable[Chunk], k1: float = 1.5, b: float = 0.75) -> None:
        # k1 caps how much repeated terms help; b sets how strongly long chunks are penalized.
        self._k1, self._b = k1, b
        # A chunk is known by its position in these lists, which is smaller than its ID.
        self._chunk_ids: list[str | None] = []
        self._positions: dict[str, int] = {}
        # Kept for the department mask applied after scoring (design rule 5).
        self._departments: list[str | None] = []
        self._lengths = array("I")
        # Positions of removed chunks, for the next new ones. Without this, the index of a
        # service that runs for months would grow with every update.
        self._free: list[int] = []
        # term -> (positions of the chunks containing it, how often it occurs in each).
        # Arrays hold plain numbers, a fraction of the memory of a list of Python objects.
        self._counts: dict[str, tuple[array, array]] = {}
        self._insert(chunks, _Reader())
        self._weigh()

    def updated(self, removed: Iterable[Chunk], added: Iterable[Chunk]) -> "BM25Index":
        """Return a new index without the removed chunks and with the added ones.

        It answers exactly like an index built from all the chunks, but only the texts given here
        are read. This index stays as it is, also when the update fails: questions still use it.
        """
        removed, added = list(removed), list(added)
        read = _Reader()
        new = copy(self)
        # What the two copies still share are the arrays in _counts. Those are never changed:
        # each one that an update touches is copied first.
        for name in ("_chunk_ids", "_positions", "_departments", "_lengths", "_free", "_counts"):
            setattr(new, name, copy(getattr(self, name)))

        gone: dict[str, list[int]] = {}
        for chunk in removed:
            position = new._positions.pop(chunk.chunk_id, None)
            if position is None:
                raise ValueError(f"Unknown chunk_id: {chunk.chunk_id!r}")
            # Not even the name of a withdrawn page may stay.
            new._chunk_ids[position] = new._departments[position] = None
            new._lengths[position] = 0
            new._free.append(position)
            for term in set(read(chunk)):
                gone.setdefault(term, []).append(position)

        for term in gone.keys() | {term for chunk in added for term in read(chunk)}:
            if term not in new._counts:
                continue
            positions, frequencies = map(copy, new._counts[term])
            for position in gone.get(term, ()):
                found = bisect_left(positions, position)
                if found == len(positions) or positions[found] != position:
                    raise ValueError("A removed chunk is not the one in the index")
                del positions[found], frequencies[found]
            if positions:
                new._counts[term] = (positions, frequencies)
            else:
                del new._counts[term]

        new._insert(added, read)
        new._weigh()
        return new

    def holds(self, chunks: Collection[Chunk]) -> bool:
        """Whether the index has exactly these chunks, each with its own department."""
        return len(self._positions) == len(chunks) and all(
            (position := self._positions.get(chunk.chunk_id)) is not None
            and self._chunk_ids[position] == chunk.chunk_id
            and self._departments[position] == chunk.department
            for chunk in chunks
        )

    def _insert(self, chunks: Iterable[Chunk], read: "_Reader") -> None:
        for chunk in chunks:
            # A repeated ID would overwrite another chunk's statistics without any error.
            if chunk.chunk_id in self._positions:
                raise ValueError(f"Duplicate chunk_id: {chunk.chunk_id!r}")
            tokens = read(chunk)
            if self._free:
                position = self._free.pop()
                self._chunk_ids[position] = chunk.chunk_id
                self._departments[position] = chunk.department
                self._lengths[position] = len(tokens)
            else:
                position = len(self._chunk_ids)
                self._chunk_ids.append(chunk.chunk_id)
                self._departments.append(chunk.department)
                self._lengths.append(len(tokens))
            self._positions[chunk.chunk_id] = position

            for term, tf in Counter(tokens).items():
                found = self._counts.get(term)
                if found is None:
                    self._counts[term] = (array("I", (position,)), array("I", (tf,)))
                elif position > found[0][-1]:
                    found[0].append(position)
                    found[1].append(tf)
                else:
                    # A reused position. The order must stay ascending, because score() needs it.
                    place = bisect_left(found[0], position)
                    found[0].insert(place, position)
                    found[1].insert(place, tf)

    def _weigh(self) -> None:
        """Work out what each term adds to the score of each chunk that contains it.

        Done again after every update, because each number depends on how many chunks there are
        and on their average length. Doing it when a question is asked made search 3 times slower.
        """
        # Corpus statistics come from ALL chunks, never from one role's subset, so a
        # chunk's score does not depend on who is asking.
        n = len(self._positions)
        avg_len = sum(self._lengths) / n if n else 0.0
        k1, b = self._k1, self._b
        # Length normalization: the same count weighs less in a longer chunk. The guard is
        # for a corpus of only empty chunks, where avg_len is zero.
        norms = [
            k1 * (1 - b + b * (length / avg_len if avg_len else 0.0)) for length in self._lengths
        ]

        # term -> (chunk positions in ascending order, what the term adds to each score).
        # Nothing here depends on the question, so it is worked out before the first one.
        self._postings: dict[str, tuple[array, array]] = {}
        gain = k1 + 1
        for term, (positions, frequencies) in self._counts.items():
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
