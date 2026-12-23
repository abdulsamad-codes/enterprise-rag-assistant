"""FastAPI entry point for the signed-token question API."""

import os
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from time import perf_counter

from argon2.exceptions import Argon2Error
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.api.auth import TokenAuth
from src.api.limits import BodyLimit, LimitExceeded, Limits, RequestId, SignInLimiter, UsageLimiter
from src.api.passwords import MAX_PASSWORD_LENGTH
from src.core.config import allowed_departments
from src.core.query_log import QueryLogger
from src.generation.answer import answer_question
from src.generation.citations import NOT_FOUND
from src.generation.groq_client import GroqClient
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from src.retrieval.live_index import IndexUnavailable, LiveIndex

# Characters, about 300 words. Search time grows with the length of the question.
MAX_QUESTION_LENGTH = 2000


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Bounded, because every name tried is remembered for a while.
    username: str = Field(max_length=256)
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)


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


class AskResponse(BaseModel):
    answer: str
    citations: list[str]
    found: bool


@dataclass(frozen=True)
class Asker:
    """Who asked, and in which request."""

    user: str
    role: str
    request_id: str


def too_many(detail: str, refused: LimitExceeded) -> HTTPException:
    return HTTPException(
        status_code=429, detail=detail, headers={"Retry-After": str(refused.retry_after)}
    )


def create_app(
    chunks: list[Chunk] | None = None,
    client_factory=GroqClient,
    auth: TokenAuth | None = None,
    db_path: str | None = None,
    clock=time.monotonic,
    limits: Limits | None = None,
) -> FastAPI:
    """Build the app with optional test dependencies; production reads configuration from the environment."""
    logger = None
    logger_lock = Lock()

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal logger
        try:
            yield
        finally:
            # A later app lifespan needs a new writer after the old one is closed.
            with logger_lock:
                previous, logger = logger, None
            if previous is not None:
                previous.close()

    # Read here, so a wrong setting stops startup instead of failing the first question.
    limiter = UsageLimiter(limits if limits is not None else Limits.from_env())
    sign_ins = SignInLimiter()

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(BodyLimit)
    # Added last, so it runs first and even a refused body gets an ID.
    app.add_middleware(RequestId)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, error: RequestValidationError):
        # Validation errors can include the original input, including login passwords.
        details = [
            {"loc": list(item["loc"]), "msg": item["msg"], "type": item["type"]}
            for item in error.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": details})

    bearer = HTTPBearer(auto_error=False)
    supplied_chunks = list(chunks) if chunks is not None else None
    database = db_path or os.environ.get("CHUNK_DB_PATH", "data/chunks.db")

    def get_logger() -> QueryLogger:
        nonlocal logger
        # Create the writer once, even when concurrent requests arrive at startup.
        with logger_lock:
            if logger is None:
                logger = QueryLogger(
                    path=os.environ.get("QUERY_LOG_PATH", "logs/queries.jsonl"),
                    content_logging=os.environ.get("QUERY_LOG_CONTENT") == "1",
                )
            return logger

    def record_sign_in(user, status, request_id):
        try:
            get_logger().record_sign_in(user=user, status=status, request_id=request_id)
        except (OSError, RuntimeError):
            raise HTTPException(status_code=503, detail="service unavailable") from None

    def record_query(asker, question, matches, answer, status, started):
        try:
            get_logger().record(
                user=asker.user,
                role=asker.role,
                request_id=asker.request_id,
                removed=answer.dropped if answer else (),
                retrieved=matches,
                citations=list(answer.citations) if answer else [],
                latency_ms=round((perf_counter() - started) * 1000, 3),
                prompt_tokens=answer.prompt_tokens if answer else None,
                completion_tokens=answer.completion_tokens if answer else None,
                status=status,
                question=question,
                answer=answer.text if answer else (NOT_FOUND if status == "not_found" else None),
            )
        except (OSError, RuntimeError):
            raise HTTPException(status_code=503, detail="service unavailable") from None

    @lru_cache(maxsize=1)
    def get_auth() -> TokenAuth:
        try:
            return auth if auth is not None else TokenAuth.from_env()
        except ValueError:
            raise HTTPException(status_code=503, detail="service unavailable") from None

    @lru_cache(maxsize=1)
    def supplied_index():
        # A corpus handed in by the caller has no file behind it, so it never changes.
        if not supplied_chunks:
            raise ValueError("Index is empty")
        return BM25Index(supplied_chunks), {chunk.chunk_id: chunk for chunk in supplied_chunks}

    live_index = LiveIndex(database, clock=clock)

    def get_index():
        try:
            return supplied_index() if supplied_chunks is not None else live_index.get()
        except (IndexUnavailable, ValueError):
            raise HTTPException(status_code=503, detail="service unavailable") from None

    def with_token(credentials: HTTPAuthorizationCredentials | None, use):
        """Pass the token to use(), and refuse a missing or invalid one."""
        # Invalid and expired tokens share one response to avoid revealing signature state.
        if credentials is None:
            raise HTTPException(status_code=401, detail="invalid or expired token")
        try:
            return use(credentials.credentials)
        except ValueError:
            raise HTTPException(status_code=401, detail="invalid or expired token") from None

    def verified_user(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> tuple[str, str]:
        """Return the user ID and role from a valid token."""
        return with_token(credentials, get_auth().identify)

    @app.post("/auth/login")
    def login(request: LoginRequest, http: Request):
        checker, request_id = get_auth(), http.state.request_id
        # An unknown name may be a password typed into the wrong field, so it is not stored.
        user = request.username if checker.knows(request.username) else None
        refusal = "busy"
        try:
            # A place first, so being turned away does not use up one of the ten attempts.
            with sign_ins.place():
                refusal = "limited"
                sign_ins.attempt(request.username)
                token = checker.login(request.username, request.password)
        except LimitExceeded as refused:
            if refused.first:
                record_sign_in(user, refusal, request_id)
            raise too_many("too many sign-in attempts, try again later", refused) from None
        except Argon2Error:
            # The check could not run, for example for lack of memory.
            record_sign_in(user, "unavailable", request_id)
            raise HTTPException(status_code=503, detail="service unavailable") from None
        # Recorded before replying, so nobody gets a token that the log does not show.
        record_sign_in(user, "failed" if token is None else "success", request_id)
        if token is None:
            raise HTTPException(status_code=401, detail="invalid credentials")
        sign_ins.succeeded(request.username)
        return {"token": token}

    @app.post("/auth/logout", status_code=204)
    def logout(
        http: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)
    ) -> None:
        # End the token first: if the log then fails, the user is still signed out.
        user = with_token(credentials, get_auth().logout)
        try:
            get_logger().record_sign_out(user=user, request_id=http.state.request_id)
        except (OSError, RuntimeError):
            raise HTTPException(status_code=503, detail="service unavailable") from None

    def probe_store() -> None:
        """Read the chunk store directly, so health does not depend on the loaded index.

        get_index keeps answering from memory for a short time after the store is lost, so
        asking it alone would report a deleted database as ok until that time runs out.
        """
        if supplied_chunks is not None:
            # The corpus was handed in, so there is no file whose loss health could report.
            return
        # Read-only, and deliberately not through ChunkStore: its constructor runs
        # CREATE TABLE IF NOT EXISTS, so opening a deleted path would CREATE an empty
        # database. Health would then report the empty store it had just made and hide the
        # loss for good. Read-only mode also refuses to open a missing file, which is the
        # check for existence, without a separate race-prone test for it.
        uri = Path(database).resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            # A real read. SQLite validates lazily, so a damaged file opens without
            # complaint and only a query finds the damage; asking whether the path exists
            # would call a corrupt database healthy.
            row = connection.execute("SELECT COUNT(*) FROM chunks").fetchone()
        finally:
            connection.close()
        if not row[0]:
            # An empty store serves nothing, and get_index already refuses one. Reporting it
            # as healthy would make the two endpoints disagree about the same database.
            raise ValueError("Store is empty")

    @app.get("/health")
    def health():
        try:
            get_index()
            probe_store()
        except (HTTPException, OSError, sqlite3.Error, ValueError):
            # Nothing from the probe reaches the caller: a driver message quotes the path,
            # and there is no guarantee of what a path holds.
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return {"status": "ok"}

    @app.post("/ask", response_model=AskResponse)
    def ask(request: AskRequest, http: Request, identity: tuple[str, str] = Depends(verified_user)):
        asker = Asker(*identity, http.state.request_id)
        started = perf_counter()
        try:
            with limiter.question(asker.user) as usage:
                return answer(request.question, asker, usage, started)
        except LimitExceeded as refused:
            if refused.first:
                record_query(asker, request.question, [], None, "limited", started)
            raise too_many("too many questions, try again later", refused) from None

    def answer(question: str, asker: Asker, usage, started: float) -> AskResponse:
        try:
            index, by_id = get_index()
        except HTTPException:
            record_query(asker, question, [], None, "unavailable", started)
            raise
        # Search scores the full corpus, then masks departments before selecting top-k.
        matches = index.search(question, allowed_departments(asker.role), k=3)
        if not matches:
            record_query(asker, question, [], None, "not_found", started)
            return AskResponse(answer=NOT_FOUND, citations=[], found=False)
        permitted = [by_id[chunk_id] for chunk_id, _score in matches]
        try:
            result = answer_question(question, permitted, client_factory())
        except Exception:
            # Provider errors may contain credentials and must never reach the caller.
            record_query(asker, question, matches, None, "unavailable", started)
            raise HTTPException(status_code=503, detail="service unavailable") from None
        # Counted before logging, so a log failure does not make the answer free.
        usage.add(result.prompt_tokens, result.completion_tokens)
        record_query(asker, question, matches, result, "found" if result.found else "not_found", started)
        return AskResponse(answer=result.text, citations=list(result.citations), found=result.found)

    return app


app = create_app()
