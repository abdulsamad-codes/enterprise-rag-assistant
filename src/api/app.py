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
from urllib.parse import urlencode

from anyio import CapacityLimiter, to_thread
from argon2.exceptions import Argon2Error
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.api.auth import COMPANY_PREFIX, TokenAuth
from src.api.limits import BodyLimit, LimitExceeded, Limits, RequestId, SignInLimiter, UsageLimiter
from src.api.oidc import (
    SIGN_IN_TIME, OidcClient, OidcSettings, ProviderUnavailable, SignInRefused, ui_address_from_env,
)
from src.api.passwords import MAX_PASSWORD_LENGTH
from src.core.config import allowed_departments
from src.core.query_log import QueryLogger
from src.generation.answer import answer_question
from src.generation.citations import NOT_FOUND
from src.generation.groq_client import GroqClient
from src.generation.shared_client import SharedClient
from src.ingestion.chunking import Chunk
from src.retrieval.bm25 import BM25Index
from src.retrieval.live_index import IndexUnavailable, LiveIndex
from src.retrieval.settings import TOP_K

# Characters, about 300 words. Search time grows with the length of the question.
MAX_QUESTION_LENGTH = 2000

OIDC_COOKIE = "oidc_sign_in"
OIDC_PATH = "/auth/oidc"
# "lax" still sends the cookie when the provider sends the browser back to us; "strict" would not.
COOKIE_OPTIONS = {"path": OIDC_PATH, "httponly": True, "samesite": "lax", "secure": True}
# These replies carry a ticket or a token: keep them out of caches and out of the address
# that a browser reports to the next site.
PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Bounded, because every name tried is remembered for a while.
    username: str = Field(max_length=256)
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)


class TicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: str = Field(max_length=128)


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


class AskResponse(BaseModel):
    answer: str
    citations: list[str]
    # The same chunks as `citations`, in the same order, with what a reader needs to find them.
    sources: list[Source]
    found: bool


@dataclass(frozen=True)
class SignIn:
    """The ways to sign in that this installation has switched on."""

    auth: TokenAuth
    # Both None when company sign-in is not configured.
    company: OidcClient | None
    ui_url: str | None


@dataclass(frozen=True)
class Asker:
    """Who asked, and in which request."""

    user: str
    role: str
    request_id: str


class StartupError(RuntimeError):
    """The service cannot start. The message is ours, so it is safe to print."""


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
    oidc: OidcClient | None = None,
    ui_url: str | None = None,
) -> FastAPI:
    """Build the app with optional test dependencies; production reads configuration from the environment."""
    logger = None
    logger_lock = Lock()
    model = SharedClient(client_factory)

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal logger
        problem = startup_problem()
        # Raised here, outside any except block, so no other error is attached: the server
        # prints those too, and they can quote a path or a setting.
        if problem:
            raise StartupError(problem)
        try:
            yield
        finally:
            model.close()
            # A later app lifespan needs a new writer after the old one is closed.
            with logger_lock:
                previous, logger = logger, None
            if previous is not None:
                previous.close()

    # Read here, so a wrong setting stops startup instead of failing the first question.
    limiter = UsageLimiter(limits if limits is not None else Limits.from_env())
    sign_ins = SignInLimiter()

    # The pages that describe the API are for developers, so they are off unless asked for.
    # Without the description at /openapi.json, FastAPI adds none of the other pages either.
    docs = os.environ.get("API_DOCS", "")
    app = FastAPI(lifespan=lifespan, openapi_url="/openapi.json" if docs == "1" else None)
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

    def record_sign_in(user, status, request_id, method="local", reason=None):
        try:
            get_logger().record_sign_in(
                user=user, status=status, request_id=request_id, method=method, reason=reason
            )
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
    def read_sign_in() -> SignIn:
        """Read the sign-in settings, or raise ValueError naming the one that is wrong."""
        if auth is not None:
            return SignIn(auth, oidc, ui_url)
        # Read together: a mistake in one part lets nobody in, instead of quietly leaving
        # only the other way to sign in.
        settings = OidcSettings.from_env()
        checker = TokenAuth.from_env(company_sign_in=settings is not None)
        if settings is None:
            return SignIn(checker, None, None)
        company = OidcClient(settings, os.environ.get("API_TOKEN_SECRET", ""))
        return SignIn(checker, company, ui_address_from_env())

    def get_sign_in() -> SignIn:
        try:
            return read_sign_in()
        except ValueError:
            raise HTTPException(status_code=503, detail="service unavailable") from None

    def get_auth() -> TokenAuth:
        return get_sign_in().auth

    def get_company() -> SignIn:
        ways = get_sign_in()
        if ways.company is None:
            raise HTTPException(status_code=404, detail="company sign-in is not configured")
        return ways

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

    def startup_problem() -> str | None:
        """Check everything a question needs, and build the index. Return what is wrong."""
        if docs not in ("", "0", "1"):
            return "API_DOCS must be 1 or 0"
        try:
            read_sign_in()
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
        if supplied_chunks is not None:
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
        if not loaded:
            return "CHUNK_DB_PATH has no readable documents: run the ingest command first"
        return None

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
        if not checker.has_local_accounts:
            # The same for every name, so it says nothing about who exists.
            raise HTTPException(status_code=403, detail="local accounts are switched off")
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

    def company_step(http: Request, ways: SignIn, step) -> RedirectResponse:
        """Run one step of a company sign-in and send the browser where it should go next.

        The person sees one message for every refusal; the log has the reason.
        """
        def back(error: str, status: str, reason=None, user=None) -> RedirectResponse:
            record_sign_in(user, status, http.state.request_id, "company", reason)
            return RedirectResponse(
                f"{ways.ui_url}?{urlencode({'error': error})}", 303, headers=PRIVATE
            )

        try:
            # Each step may wait for the provider, so it needs a place like any sign-in.
            with sign_ins.place():
                return step()
        except LimitExceeded as refused:
            if refused.first:
                return back("sign_in_unavailable", "busy")
            return RedirectResponse(
                f"{ways.ui_url}?error=sign_in_unavailable", 303, headers=PRIVATE
            )
        except ProviderUnavailable:
            return back("sign_in_unavailable", "unavailable")
        except SignInRefused as refused:
            user = None if refused.user is None else COMPANY_PREFIX + refused.user
            return back("sign_in_failed", "failed", refused.reason, user)

    @app.get(OIDC_PATH + "/start")
    def company_start(http: Request):
        ways = get_company()

        def step():
            address, cookie = ways.company.start()
            reply = RedirectResponse(address, 303, headers=PRIVATE)
            reply.set_cookie(
                OIDC_COOKIE, cookie, max_age=int(SIGN_IN_TIME.total_seconds()), **COOKIE_OPTIONS
            )
            return reply

        return company_step(http, ways, step)

    @app.get(OIDC_PATH + "/callback")
    def company_callback(
        http: Request, state: str | None = None, code: str | None = None, error: str | None = None
    ):
        ways = get_company()

        def step():
            if error is not None:
                # Anyone can write this value into an address, so its text is not recorded.
                raise SignInRefused("refused_by_provider")
            user, role = ways.company.finish(http.cookies.get(OIDC_COOKIE), state, code)
            ticket = ways.auth.issue_ticket(user, role)
            return RedirectResponse(
                f"{ways.ui_url}?{urlencode({'ticket': ticket})}", 303, headers=PRIVATE
            )

        reply = company_step(http, ways, step)
        # One attempt for each cookie, whatever the result.
        reply.delete_cookie(OIDC_COOKIE, **COOKIE_OPTIONS)
        return reply

    @app.post("/auth/ticket")
    def exchange_ticket(request: TicketRequest, http: Request):
        checker, request_id = get_company().auth, http.state.request_id
        try:
            user, role = checker.redeem(request.ticket)
        except ValueError:
            record_sign_in(None, "failed", request_id, "company", "invalid_ticket")
            return JSONResponse(
                status_code=401, content={"detail": "invalid or expired ticket"}, headers=PRIVATE
            )
        # Recorded before the token exists, so nobody holds one that the log does not show.
        record_sign_in(COMPANY_PREFIX + user, "success", request_id, "company")
        return JSONResponse({"token": checker.issue(user, role)}, headers=PRIVATE)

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

    @app.get("/health/live")
    async def live():
        """Say that the process is running, so a supervisor knows when to restart it.

        It reads nothing: a restart cannot repair a lost database. Being async, it needs no
        worker thread and still answers when all of them are taken.
        """
        return {"status": "ok"}

    # /health came first and keeps its meaning for whatever already calls it.
    @app.get("/health")
    @app.get("/health/ready")
    def ready():
        try:
            get_index()
            probe_store()
        except (HTTPException, OSError, sqlite3.Error, ValueError):
            # Nothing from the probe reaches the caller: a driver message quotes the path,
            # and there is no guarantee of what a path holds.
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return {"status": "ok"}

    @app.post("/ask", response_model=AskResponse)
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
                    record_query, asker, request.question, [], None, "limited", started
                )
            raise too_many("too many questions, try again later", refused) from None

    def answer(question: str, asker: Asker, usage, started: float) -> AskResponse:
        try:
            index, by_id = get_index()
        except HTTPException:
            record_query(asker, question, [], None, "unavailable", started)
            raise
        # Search scores the full corpus, then masks departments before selecting top-k.
        matches = index.search(question, allowed_departments(asker.role), k=TOP_K)
        if not matches:
            record_query(asker, question, [], None, "not_found", started)
            return AskResponse(answer=NOT_FOUND, citations=[], sources=[], found=False)
        permitted = [by_id[chunk_id] for chunk_id, _score in matches]
        try:
            result = answer_question(question, permitted, model.get())
        except Exception:
            # Provider errors may contain credentials and must never reach the caller.
            record_query(asker, question, matches, None, "unavailable", started)
            raise HTTPException(status_code=503, detail="service unavailable") from None
        # Counted before logging, so a log failure does not make the answer free.
        usage.add(result.prompt_tokens, result.completion_tokens)
        record_query(asker, question, matches, result, "found" if result.found else "not_found", started)
        # Read from our own chunks, after the citation check: the model supplies only IDs, so it
        # cannot name a false title, section or page.
        cited = [by_id[chunk_id] for chunk_id in result.citations]
        return AskResponse(
            answer=result.text,
            citations=list(result.citations),
            sources=[
                Source(id=chunk.chunk_id, title=chunk.title, section=chunk.section, page=chunk.page)
                for chunk in cited
            ],
            found=result.found,
        )

    return app


app = create_app()
