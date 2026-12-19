"""FastAPI entry point for the signed-token question API."""

import os
import sqlite3
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from threading import Lock
from time import perf_counter

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, field_validator

from src.api.auth import TokenAuth
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS, allowed_departments
from src.core.query_log import QueryLogger
from src.generation.answer import answer_question
from src.generation.citations import NOT_FOUND
from src.generation.groq_client import GroqClient
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str
    password: str


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str

    @field_validator("question")
    @classmethod
    def require_question(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Question must not be blank")
        return value


class AskResponse(BaseModel):
    answer: str
    citations: list[str]
    found: bool


def create_app(
    chunks: list[Chunk] | None = None,
    client_factory=GroqClient,
    auth: TokenAuth | None = None,
    db_path: str | None = None,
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

    app = FastAPI(lifespan=lifespan)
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

    def record_query(role, question, matches, answer, status, started):
        nonlocal logger
        try:
            # Create the writer once, even when concurrent requests arrive at startup.
            with logger_lock:
                if logger is None:
                    logger = QueryLogger(
                        path=os.environ.get("QUERY_LOG_PATH", "logs/queries.jsonl"),
                        content_logging=os.environ.get("QUERY_LOG_CONTENT") == "1",
                    )
            logger.record(
                role=role,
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
    def get_index():
        # The offline corpus is loaded once so every role uses the same BM25 statistics.
        try:
            if supplied_chunks is not None:
                corpus = supplied_chunks
            else:
                if not Path(database).is_file():
                    raise ValueError("Database unavailable")
                store = ChunkStore(database)
                try:
                    corpus = store.get_chunks(KNOWN_DEPARTMENTS)
                finally:
                    store.close()
            if not corpus:
                raise ValueError("Index is empty")
            return BM25Index(corpus), {chunk.chunk_id: chunk for chunk in corpus}
        except (OSError, sqlite3.Error, ValueError):
            raise HTTPException(status_code=503, detail="service unavailable") from None

    def verified_role(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> str:
        # Invalid and expired tokens share one response to avoid revealing signature state.
        if credentials is None:
            raise HTTPException(status_code=401, detail="invalid or expired token")
        try:
            return get_auth().verify(credentials.credentials)
        except ValueError:
            raise HTTPException(status_code=401, detail="invalid or expired token") from None

    @app.post("/auth/login")
    def login(request: LoginRequest):
        token = get_auth().login(request.username, request.password)
        if token is None:
            raise HTTPException(status_code=401, detail="invalid credentials")
        return {"token": token}

    @app.get("/health")
    def health():
        try:
            get_index()
        except HTTPException:
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return {"status": "ok"}

    @app.post("/ask", response_model=AskResponse)
    def ask(request: AskRequest, role: str = Depends(verified_role)):
        started = perf_counter()
        try:
            index, by_id = get_index()
        except HTTPException:
            record_query(role, request.question, [], None, "unavailable", started)
            raise
        # Search scores the full corpus, then masks departments before selecting top-k.
        matches = index.search(request.question, allowed_departments(role), k=3)
        if not matches:
            record_query(role, request.question, [], None, "not_found", started)
            return AskResponse(answer=NOT_FOUND, citations=[], found=False)
        permitted = [by_id[chunk_id] for chunk_id, _score in matches]
        try:
            answer = answer_question(request.question, permitted, client_factory())
        except Exception:
            # Provider errors may contain credentials and must never reach the caller.
            record_query(role, request.question, matches, None, "unavailable", started)
            raise HTTPException(status_code=503, detail="service unavailable") from None
        record_query(role, request.question, matches, answer, "found" if answer.found else "not_found", started)
        return AskResponse(answer=answer.text, citations=list(answer.citations), found=answer.found)

    return app


app = create_app()
