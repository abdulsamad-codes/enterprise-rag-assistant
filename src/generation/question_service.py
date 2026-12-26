"""The steps from a question to its sources, for every caller: the API, the commands and later
a chat page. Kept in one place, so a change to the access filter cannot miss one of them."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Protocol

from src.core.config import allowed_departments
from src.generation.answer import LLMClient, answer_question
from src.generation.citations import NOT_FOUND, Answer
from src.generation.safe_text import safe_answer, safe_name
from src.ingestion.chunking import Chunk
from src.retrieval.settings import TOP_K


class SearchIndex(Protocol):
    """Any search that hides other departments BEFORE it takes the best k (design rule 5)."""

    def search(
        self, query: str, departments: frozenset[str], k: int
    ) -> list[tuple[str, float]]: ...


# An index and the chunks it was built from, by ID. Handed over together, because an ID from
# one copy of the documents may stand for another text in the next copy.
Corpus = tuple[SearchIndex, Mapping[str, Chunk]]


@dataclass(frozen=True)
class Found:
    """What one role may read about a question, best match first."""

    question: str
    # The chunk IDs with their scores, for the query log (FR-08).
    matches: tuple[tuple[str, float], ...]
    chunks: tuple[Chunk, ...]


@dataclass(frozen=True)
class Reply:
    answer: Answer
    # The cited chunks, in the order of the citations, with names that are safe to show.
    sources: tuple[Chunk, ...]


def as_source(chunk: Chunk) -> Chunk:
    """The chunk as a reader may see it. A page's author writes the title, headings and text."""
    return replace(
        chunk,
        title=safe_name(chunk.title),
        section=safe_name(chunk.section),
        text=safe_answer(chunk.text),
    )


class QuestionService:
    """Searches for a role and answers from what it found. It keeps nothing between questions.

    `corpus` and `model` are called when they are needed: the service swaps in a new copy of
    the documents while it runs, and a question without results needs no model at all.
    """

    def __init__(self, corpus: Callable[[], Corpus], model: Callable[[], LLMClient]) -> None:
        self._corpus = corpus
        self._model = model

    def search(self, question: str, role: str, k: int = TOP_K) -> Found:
        """Return the best k chunks the role may read. An unknown role raises ValueError."""
        # First, so an unknown role is refused before anything is loaded (design rule 3).
        departments = allowed_departments(role)
        index, by_id = self._corpus()
        matches = tuple(index.search(question, departments, k))
        return Found(question, matches, tuple(by_id[chunk_id] for chunk_id, _score in matches))

    def answer(self, found: Found) -> Reply:
        """Ask the model about these chunks only. Its errors are passed on unchanged.

        They may quote the API key, so the caller must not show them. They are never turned
        into "not found", which would claim that the documents hold no answer.
        """
        if not found.chunks:
            # The same for a blocked page and a missing one (design rule 4).
            return Reply(Answer(NOT_FOUND, (), False, ()), ())
        answer = answer_question(found.question, list(found.chunks), self._model())
        # Looked up among the chunks the model was given. It supplies only IDs, so it cannot
        # name a false title, section or page.
        sent = {chunk.chunk_id: chunk for chunk in found.chunks}
        return Reply(answer, tuple(as_source(sent[chunk_id]) for chunk_id in answer.citations))
