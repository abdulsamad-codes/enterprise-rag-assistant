"""The address that answers questions."""

import logging
from collections.abc import Callable
from time import perf_counter

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, field_validator

from src.api.errors import too_many, unavailable
from src.api.limits import LimitExceeded, UsageLimiter
from src.api.records import Asker, Records
from src.generation.citations import NOT_FOUND
from src.generation.provider import UnfinishedReply
from src.generation.question_service import QuestionService

# The server's own output, not the audit log.
_output = logging.getLogger(__name__)

# Characters, about 300 words. Search time grows with the length of the question.
MAX_QUESTION_LENGTH = 2000


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str

    @field_validator("question")
    @classmethod
    def require_question(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Question must not be blank")
        if len(value) > MAX_QUESTION_LENGTH:
            raise ValueError(f"Question must be at most {MAX_QUESTION_LENGTH} characters")
        return value


class Source(BaseModel):
    id: str
    # Empty when the page has no title.
    title: str | None
    # The heading the text stands under. Empty for a PDF and for text above the first heading.
    section: str | None
    # Where the text is in a PDF, counted from 1. Empty for Markdown, which has no pages.
    page: int | None
    # The passage itself, so a person can check the answer against it.
    text: str


class AskResponse(BaseModel):
    answer: str
    citations: list[str]
    # The same chunks as `citations`, in the same order, with what a reader needs to find them.
    sources: list[Source]
    found: bool


def _report_failed_search(error: Exception) -> None:
    """Tell the administrator what kind of error it was. The person asking sees only a 503."""
    if isinstance(error, HTTPException):
        # Made by get_index for the caller. The error it replaced says more.
        error = error.__context__ or error
    # Only the type: a message can quote the question, a page or a path.
    _output.error("A search failed: %s", type(error).__name__)


def question_router(
    questions: QuestionService, limiter: UsageLimiter, records: Records, verified_user: Callable
) -> APIRouter:
    """Build /ask. verified_user gives the user ID and role of a valid token, or refuses."""
    router = APIRouter()

    @router.post("/ask", response_model=AskResponse)
    async def ask(
        request: AskRequest, http: Request, identity: tuple[str, str] = Depends(verified_user)
    ):
        asker = Asker(*identity, http.state.request_id)
        started = perf_counter()
        try:
            # Checked before a thread is used, so a refused question never waits for one.
            with limiter.question(asker.user) as usage:
                # A question waits seconds for the model. In the shared threads, enough of
                # them would leave none for signing in. A limiter of its own takes this call
                # out of that shared count; the usage limit above is what bounds the total.
                return await to_thread.run_sync(
                    answer, request.question, asker, usage, started, limiter=CapacityLimiter(1)
                )
        except LimitExceeded as refused:
            if refused.first:
                # In a thread, because the first record of all opens the log file.
                await to_thread.run_sync(
                    records.query, asker, request.question, [], None, "limited", started
                )
            raise too_many("too many questions, try again later", refused) from None

    def answer(question: str, asker: Asker, usage, started: float) -> AskResponse:
        try:
            found = questions.search(question, asker.role)
        except HTTPException as error:
            _report_failed_search(error)
            records.query(asker, question, [], None, "unavailable", started)
            raise
        except Exception as error:
            # The embedding model can fail. Answering from keyword search alone would hide that.
            _report_failed_search(error)
            records.query(asker, question, [], None, "unavailable", started)
            raise unavailable() from None
        if not found.matches:
            records.query(asker, question, [], None, "not_found", started)
            return AskResponse(answer=NOT_FOUND, citations=[], sources=[], found=False)
        try:
            reply = questions.answer(found)
        except UnfinishedReply as unfinished:
            # Paid for, so it counts like any other reply although nobody can read it.
            usage.add(unfinished.prompt_tokens, unfinished.completion_tokens)
            records.query(
                asker, question, found.matches, None, "unavailable", started, cost=unfinished
            )
            raise unavailable() from None
        except Exception:
            # Provider errors may contain credentials and must never reach the caller.
            records.query(asker, question, found.matches, None, "unavailable", started)
            raise unavailable() from None
        result = reply.answer
        # Counted before logging, so a log failure does not make the answer free.
        usage.add(result.prompt_tokens, result.completion_tokens)
        records.query(asker, question, found.matches, result, "found" if result.found else "not_found", started)
        return AskResponse(
            answer=result.text,
            citations=list(result.citations),
            sources=[
                Source(
                    id=chunk.chunk_id,
                    title=chunk.title,
                    section=chunk.section,
                    page=chunk.page,
                    text=chunk.text,
                )
                for chunk in reply.sources
            ],
            found=result.found,
        )

    return router
