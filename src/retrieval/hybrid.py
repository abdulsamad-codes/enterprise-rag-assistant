"""Search by words and by meaning together, merged by rank.

The design is docs/09-embeddings-design.md, sections 2 and 3. Nothing here is used unless search
by meaning is switched on, and importing this file does not load numpy, which is optional.
"""

from collections.abc import Mapping, Sequence

from src.core.chunk_store import VECTOR_LENGTH
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from src.retrieval.embeddings import EmbeddingModel

# How many results each search gives to the merge, unless the caller wants more in the end.
CANDIDATES = 20

# The usual constant of reciprocal rank fusion, as in our trial. It keeps the first few ranks
# close together, so a chunk that both searches find beats one that only one of them puts first.
RRF_CONSTANT = 60

# How far a vector's length may be from 1. The model's own vectors differ only in the last digits.
LENGTH_TOLERANCE = 0.001

Results = list[tuple[str, float]]


def _check(departments: frozenset[str], k: int) -> None:
    # The same errors as BM25Index.search, and before any work is done.
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")
    # Fail closed: a misspelled department is an error, not a silently smaller result.
    unknown_departments = sorted(departments - KNOWN_DEPARTMENTS)
    if unknown_departments:
        raise ValueError("Unknown departments: " + ", ".join(unknown_departments))


def merge(first: Results, second: Results, k: int) -> Results:
    """Merge two ranked lists into the best k (reciprocal rank fusion).

    Only the ranks count: the two searches score on different scales. The new score orders the
    results and says nothing about how good they are (design rule 6).
    """
    scores: dict[str, float] = {}
    for ranked in (first, second):
        for rank, (chunk_id, _score) in enumerate(ranked, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1 / (RRF_CONSTANT + rank)
    # Equal scores are common here, and the chunk ID makes their order the same every time.
    return sorted(scores.items(), key=lambda found: (-found[1], found[0]))[:k]


class VectorIndex:
    """Finds the chunks whose vectors are closest to a question's. Never modified once built."""

    def __init__(self, chunks: list[Chunk], vectors: Mapping[str, Sequence[float]]) -> None:
        import numpy  # Here, because this package is optional.

        self._numpy = numpy
        ids: dict[str, list[str]] = {}
        rows: dict[str, list] = {}
        # Sorted, so that a stable sort by similarity leaves equal ones in the order of their IDs.
        # We go through the chunks and not the vectors: the caller may have left out chunks with
        # an outdated label, and a chunk's own label is what decides who may see it.
        for chunk in sorted(chunks, key=lambda chunk: chunk.chunk_id):
            vector = vectors.get(chunk.chunk_id)
            if vector is None:
                continue  # ingest has not made it yet. The word search still finds this chunk.
            row = numpy.asarray(vector, dtype=numpy.float32)
            # Multiplying compares directions only if every length is 1: a longer vector would
            # win too often. Written so that NaN fails, because every comparison with it is false.
            if row.shape != (VECTOR_LENGTH,) or not (
                abs(numpy.linalg.norm(row) - 1) < LENGTH_TOLERANCE
            ):
                raise ValueError(f"The vector of {chunk.chunk_id} is damaged")
            ids.setdefault(chunk.department, []).append(chunk.chunk_id)
            rows.setdefault(chunk.department, []).append(row)
        # One block of rows per department, so hidden ones are not even read during a search.
        self._ids = ids
        self._rows = {department: numpy.stack(found) for department, found in rows.items()}

    def search(self, vector: Sequence[float], departments: frozenset[str], k: int) -> Results:
        """Return the k closest permitted chunks with their similarity, closest first."""
        _check(departments, k)
        numpy = self._numpy
        question = numpy.asarray(vector, dtype=numpy.float32)
        found = []
        # The access filter: only these blocks are compared, so no hidden chunk can take a place.
        for department in departments & self._rows.keys():
            similarities = self._rows[department] @ question
            best = numpy.argsort(-similarities, kind="stable")[:k]
            ids = self._ids[department]
            # Negated so that the smallest pair is the best result, as in BM25Index.
            found.extend((-float(similarities[row]), ids[row]) for row in best)
        return [(chunk_id, -similarity) for similarity, chunk_id in sorted(found)[:k]]


class HybridIndex:
    """Both searches behind the same method as BM25Index. Threads can share it."""

    def __init__(
        self, chunks: list[Chunk], vectors: Mapping[str, Sequence[float]], model: EmbeddingModel
    ) -> None:
        self._words = BM25Index(chunks)
        self._meaning = VectorIndex(chunks, vectors)
        self._model = model

    def search(self, query: str, departments: frozenset[str], k: int = 20) -> Results:
        _check(departments, k)
        if not departments:
            return []  # Nothing may be read, so the model has nothing to do.
        candidates = max(CANDIDATES, k)
        # Each search hides other departments before it takes its best (design rule 5).
        by_words = self._words.search(query, departments, candidates)
        # A failure of the model is passed on. Answering from the words alone would hide it.
        by_meaning = self._meaning.search(self._model.embed(query), departments, candidates)
        return merge(by_words, by_meaning, k)
