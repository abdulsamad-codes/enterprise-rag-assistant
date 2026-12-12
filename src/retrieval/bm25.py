import math
from collections import Counter

from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval.tokenizer import tokenize


class BM25Index:
    def __init__(self, chunks: list[Chunk], k1: float = 1.5, b: float = 0.75) -> None:
        # k1 caps how much repeated terms help; b sets how strongly long chunks are penalized.
        self._k1 = k1
        self._b = b
        # Per-chunk term counts and lengths, keyed by chunk_id, tokenized once at build time.
        self._term_counts: dict[str, Counter[str]] = {}
        self._lengths: dict[str, int] = {}
        self._departments: dict[str, str] = {}

        for chunk in chunks:
            # A repeated ID would overwrite another chunk's statistics without any error.
            if chunk.chunk_id in self._term_counts:
                raise ValueError(f"Duplicate chunk_id: {chunk.chunk_id!r}")
            tokens = tokenize(chunk.text)
            self._term_counts[chunk.chunk_id] = Counter(tokens)
            self._lengths[chunk.chunk_id] = len(tokens)
            # Kept for the department mask applied after scoring (design rule 5).
            self._departments[chunk.chunk_id] = chunk.department

        # Corpus statistics come from ALL chunks, never from one role's subset, so a
        # chunk's score does not depend on who is asking.
        self._n = len(self._term_counts)
        self._avg_len = sum(self._lengths.values()) / self._n if self._n else 0.0
        # Document frequency: in how many chunks each term appears at least once.
        self._df: Counter[str] = Counter()
        for counts in self._term_counts.values():
            self._df.update(counts.keys())

    def _idf(self, term: str) -> float:
        df = self._df[term]
        # The "1 +" keeps IDF positive even for a term found in most chunks.
        return math.log(1 + (self._n - df + 0.5) / (df + 0.5))

    def score(self, query: str, chunk_id: str) -> float:
        # Unknown IDs raise KeyError here instead of quietly scoring as zero.
        counts = self._term_counts[chunk_id]
        length = self._lengths[chunk_id]
        # Guard against a corpus of only empty chunks, where avg_len is zero.
        length_ratio = length / self._avg_len if self._avg_len else 0.0

        total = 0.0
        # Each distinct query term counts once, so repeating a word in the question
        # does not inflate the score.
        for term in set(tokenize(query)):
            tf = counts[term]
            if tf == 0:
                continue
            # Length normalization: the same count weighs less in a longer chunk.
            denominator = tf + self._k1 * (1 - self._b + self._b * length_ratio)
            total += self._idf(term) * tf * (self._k1 + 1) / denominator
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

        # Design rule 5: score every chunk first ...
        scored = [
            (chunk_id, self.score(query, chunk_id)) for chunk_id in self._term_counts
        ]
        # ... THEN mask departments the caller may not see. Zero scores are dropped
        # because a chunk with no query term is not a match. An empty set allows nothing.
        allowed = [
            (chunk_id, score)
            for chunk_id, score in scored
            if self._departments[chunk_id] in departments and score > 0
        ]
        # Best score first; chunk_id breaks ties so results never depend on load order.
        allowed.sort(key=lambda result: (-result[1], result[0]))
        # The top-k cut comes last, so hidden chunks cannot use up any of the k places.
        return allowed[:k]
