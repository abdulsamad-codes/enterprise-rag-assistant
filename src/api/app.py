"""FastAPI entry point for the signed-token question API.

It reads the settings, connects the parts and checks them at startup. The addresses are in
sign_in.py, questions.py and health.py.
"""

import asyncio
import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from functools import lru_cache

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from src.api.admin import AdminKeys, admin_router
from src.api.auth import TokenAuth
from src.api.errors import unavailable
from src.api.health import health_router
from src.api.limits import BodyLimit, Limits, RequestId, UsageLimiter
from src.api.oidc import OidcClient
from src.api.page import PageError, page_router, read_page
# MAX_QUESTION_LENGTH is not used here, but other code imports it from this module.
from src.api.questions import MAX_QUESTION_LENGTH, question_router
from src.api.records import Records
from src.api.sign_in import SignInWays, sign_in_router
from src.core.config import ACCESS_CONFIG
from src.core.query_log import QueryLogger
from src.generation.model_client import model_client
from src.generation.question_service import QuestionService
from src.generation.shared_client import SharedClient
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from src.retrieval.embeddings import EmbeddingModelError, embedding_model
from src.retrieval.live_index import IndexUnavailable, LiveIndex


# How often to look for floods of failed sign-ins whose minute is over.
FLOOD_CHECK_SECONDS = 1


class StartupError(RuntimeError):
    """The service cannot start. The message is ours, so it is safe to print."""


def _access_rules_in_use() -> str:
    """One line for the administrator. It holds no name from the file and not its path."""
    if ACCESS_CONFIG is None:
        return "Using the demo access rules: not for real documents"
    roles, rules = len(ACCESS_CONFIG.roles), len(ACCESS_CONFIG.path_rules)
    return (
        f"Access rules: {roles} role{'s' if roles > 1 else ''}, "
        f"{rules} path rule{'s' if rules > 1 else ''}, SHA-256 {ACCESS_CONFIG.sha256}"
    )


def _hide_queries(record: logging.LogRecord) -> bool:
    """Cut each address in the web server's output at the "?".

    After a company sign-in that part holds the one-time code or the ticket.
    """
    if isinstance(record.args, tuple):
        # Every text is cut, so this does not depend on the order the web server uses.
        record.args = tuple(
            value.partition("?")[0] if isinstance(value, str) else value for value in record.args
        )
    return True


def create_app(
    chunks: list[Chunk] | None = None,
    client_factory=model_client,
    auth: TokenAuth | None = None,
    db_path: str | None = None,
    clock=time.monotonic,
    limits: Limits | None = None,
    oidc: OidcClient | None = None,
    ui_url: str | None = None,
) -> FastAPI:
    """Build the app with optional test dependencies; production reads configuration from the environment."""
    model = SharedClient(client_factory)

    def make_logger() -> QueryLogger:
        return QueryLogger(
            path=os.environ.get("QUERY_LOG_PATH", "logs/queries.jsonl"),
            content_logging=os.environ.get("QUERY_LOG_CONTENT") == "1",
        )

    records = Records(make_logger)
    sign_in = SignInWays(auth, oidc, ui_url, records)
    admins = lru_cache(maxsize=1)(AdminKeys.from_env)

    async def write_counts():
        # A flood can simply end, and then no later failure would bring its number.
        while True:
            await asyncio.sleep(FLOOD_CHECK_SECONDS)
            records.write_counts()

    @asynccontextmanager
    async def lifespan(_app):
        # Here, because the web server sets up its output only after this file is loaded.
        logging.getLogger("uvicorn.access").addFilter(_hide_queries)
        problem = startup_problem() or records.problem()
        # Raised here, outside any except block, so no other error is attached: the server
        # prints those too, and they can quote a path or a setting.
        if problem:
            raise StartupError(problem)
        # To the server's own output. The audit log has the same value with every question.
        print(_access_rules_in_use(), file=sys.stderr, flush=True)
        counts = asyncio.create_task(write_counts())
        try:
            yield
        finally:
            counts.cancel()
            model.close()
            records.close()

    # Read here, so a wrong setting stops startup instead of failing the first question.
    limits = limits if limits is not None else Limits.from_env()
    limiter = UsageLimiter(limits)

    # The pages that describe the API are for developers, so they are off unless asked for.
    # Without the description at /openapi.json, FastAPI adds none of the other pages either.
    docs = os.environ.get("API_DOCS", "")
    app = FastAPI(lifespan=lifespan, openapi_url="/openapi.json" if docs == "1" else None)
    app.add_middleware(BodyLimit, seconds=limits.request_body_seconds)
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

    # The chat page is optional. Checked here and reported at startup, like the other settings.
    folder = os.environ.get("PAGE_DIR", "")
    page, page_problem = {}, None
    try:
        page = read_page(folder) if folder else {}
    except PageError as error:
        page_problem = str(error)

    supplied_chunks = list(chunks) if chunks is not None else None
    database = db_path or os.environ.get("CHUNK_DB_PATH", "data/chunks.db")

    @lru_cache(maxsize=1)
    def supplied_index():
        # A corpus handed in by the caller has no file behind it, so it never changes.
        if not supplied_chunks:
            raise ValueError("Index is empty")
        return BM25Index(supplied_chunks), {chunk.chunk_id: chunk for chunk in supplied_chunks}

    # Loaded at most once, because it takes seconds and much memory.
    load_embeddings = lru_cache(maxsize=1)(embedding_model)
    live_index = LiveIndex(database, clock=clock, model=load_embeddings)

    def get_index():
        try:
            return supplied_index() if supplied_chunks is not None else live_index.get()
        except (IndexUnavailable, ValueError):
            raise unavailable() from None

    questions = QuestionService(get_index, model.get)

    def startup_problem() -> str | None:
        """Check everything a question needs, and build the index. Return what is wrong."""
        if docs not in ("", "0", "1"):
            return "API_DOCS must be 1 or 0"
        if page_problem:
            return page_problem
        try:
            sign_in.read()
            admins()
            model.get()
        except ValueError as error:
            return str(error)  # Ours: each names a setting and never its value.
        except Exception as error:
            # Anything else comes from a library, and its message may quote the API key.
            return f"The model client could not be created: {type(error).__name__}"
        try:
            # The slow part of a first call, so nobody's question has to wait for it.
            model.prepare()
        except Exception as error:
            # Apart from the step above, because here even a ValueError is a library's.
            return f"The model client could not be created: {type(error).__name__}"
        try:
            embeddings = load_embeddings()
        except EmbeddingModelError as error:
            return str(error)  # Ours: it names a setting and never its value.
        except Exception as error:
            return f"The embedding model could not be loaded: {type(error).__name__}"
        if supplied_chunks is not None:
            if embeddings is not None:
                return "EMBEDDINGS_ENABLED needs a database: a supplied corpus has no vectors"
            if not supplied_chunks:
                return "The supplied corpus is empty"
            supplied_index()
            return None
        try:
            live_index.get()
        except IndexUnavailable:
            loaded = False
        else:
            loaded = True
        if live_index.mislabelled:
            count = live_index.mislabelled
            return (
                f"{count} stored document{'s' if count > 1 else ''} no longer match the path "
                "rules: run the ingest command, then start again"
            )
        if not loaded and embeddings is not None:
            # A damaged vector ends here too, and ingest does not repair one.
            return (
                "CHUNK_DB_PATH has no readable documents, or a stored vector is damaged: run the "
                "ingest command. If that does not help, delete the database and run it again"
            )
        if not loaded:
            return "CHUNK_DB_PATH has no readable documents: run the ingest command first"
        if live_index.without_vectors:
            count = live_index.without_vectors
            return (
                f"{count} stored document{'s' if count > 1 else ''} without current vectors: "
                "run the ingest command with EMBEDDINGS_ENABLED=1, then start again"
            )
        return None

    app.include_router(sign_in_router(sign_in, limits, records))
    app.include_router(admin_router(admins, sign_in, records))
    file_to_check = database if supplied_chunks is None else None
    app.include_router(health_router(get_index, file_to_check, records.working))
    app.include_router(question_router(questions, limiter, records, sign_in.verified_user))
    # Last, so an address of the API always wins.
    app.include_router(page_router(page))
    return app


app = create_app()
