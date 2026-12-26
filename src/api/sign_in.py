"""Signing in and out: local accounts, company sign-in, and checking a token."""

import os
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlencode

from anyio import CapacityLimiter, to_thread
from argon2.exceptions import Argon2Error
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from src.api.auth import COMPANY_PREFIX, TOKEN_TIME, TokenAuth, TokenRefused
from src.api.errors import too_many, unavailable
from src.api.limits import GaveUp, LimitExceeded, Limits, LineFull, SignInLimiter, SignInLine
from src.api.oidc import (
    SIGN_IN_TIME, OidcClient, OidcSettings, ProviderUnavailable, SignInRefused, ui_address_from_env,
)
from src.api.passwords import MAX_PASSWORD_LENGTH
from src.api.records import Records
from src.api.token_store import AccessEnded

OIDC_COOKIE = "oidc_sign_in"
OIDC_PATH = "/auth/oidc"
# "lax" still sends the cookie when the provider sends the browser back to us; "strict" would not.
COOKIE_OPTIONS = {"path": OIDC_PATH, "httponly": True, "samesite": "lax", "secure": True}
# These replies carry a ticket or a token: keep them out of caches and out of the address
# that a browser reports to the next site.
PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

# The chat page keeps its token in this cookie, so a reload does not sign anybody out. No script
# can read it, and "strict" never sends it when another website starts the request. Browsers
# accept a name with __Host- only for our own address.
PAGE_COOKIE = "__Host-thalven"
PAGE_COOKIE_OPTIONS = {"path": "/", "httponly": True, "samesite": "strict", "secure": True}
# The second lock: a browser lets another website add this header only if we allow it.
PAGE_HEADER = "X-Thalven-Page"

bearer = HTTPBearer(auto_error=False)


def from_page(http: Request) -> bool:
    return http.headers.get(PAGE_HEADER) == "1"


def sent_token(
    http: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)
) -> str | None:
    """Return the token of a request: from its header, or from the cookie of the chat page."""
    if "Authorization" in http.headers:
        # It alone counts, even when it is wrong. Otherwise a program could act as whoever is
        # signed in on the page.
        return credentials.credentials if credentials else None
    return http.cookies.get(PAGE_COOKIE) if from_page(http) else None


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Bounded, because every name tried is remembered for a while.
    username: str = Field(max_length=256)
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)


class TicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: str = Field(max_length=128)


@dataclass(frozen=True)
class SignIn:
    """The ways to sign in that this installation has switched on."""

    auth: TokenAuth
    # Both None when company sign-in is not configured.
    company: OidcClient | None
    ui_url: str | None


class SignInWays:
    """Find out who may sign in and how, and who a token belongs to."""

    def __init__(
        self, auth: TokenAuth | None = None, company: OidcClient | None = None,
        ui_url: str | None = None, records: Records | None = None,
    ) -> None:
        """Use what is given, or read the settings from the environment when auth is None."""
        self._supplied = None if auth is None else SignIn(auth, company, ui_url)
        self._records = records
        # Kept after the first success, because the tokens in use live inside it.
        self.read = lru_cache(maxsize=1)(self._read)

    def _read(self) -> SignIn:
        """Read the sign-in settings, or raise ValueError naming the one that is wrong."""
        if self._supplied is not None:
            return self._supplied
        # Read together: a mistake in one part lets nobody in, instead of quietly leaving
        # only the other way to sign in.
        settings = OidcSettings.from_env()
        checker = TokenAuth.from_env(company_sign_in=settings is not None)
        if settings is None:
            return SignIn(checker, None, None)
        company = OidcClient(settings, os.environ.get("API_TOKEN_SECRET", ""))
        return SignIn(checker, company, ui_address_from_env())

    def get(self) -> SignIn:
        try:
            return self.read()
        except ValueError:
            raise unavailable() from None

    def get_company(self) -> SignIn:
        ways = self.get()
        if ways.company is None:
            raise HTTPException(status_code=404, detail="company sign-in is not configured")
        return ways

    def verified_user(
        self, http: Request, token: str | None = Depends(sent_token)
    ) -> tuple[str, str]:
        """Return the user ID and role from a valid token."""
        return self.use_token(http, token, self.get().auth.identify)

    def use_token(self, http: Request, token: str | None, use):
        """Pass the token to use(). Refuse a missing or invalid one, and record why."""
        if token is None:
            self._refused(http, "no_token")
            raise invalid_token()
        try:
            return use(token)
        except TokenRefused as refused:
            self._refused(http, refused.reason, refused.user)
            raise invalid_token() from None

    def _refused(self, http: Request, reason: str, user: str | None = None) -> None:
        # Through the flood protection: anyone can send wrong tokens without end.
        self._records.anonymous_failure(
            http.state.request_id, "failed", reason, "token", user
        )


def invalid_token() -> HTTPException:
    """The one reply for every refused token, so nobody learns why it was refused."""
    return HTTPException(status_code=401, detail="invalid or expired token")


async def in_own_thread(work, *args):
    """Run slow work outside the event loop and outside the shared threads.

    A limiter of its own takes a call out of the shared count, so sign-ins cannot use up the
    threads that health checks need. The places in the line bound the slow ones.
    """
    return await to_thread.run_sync(work, *args, limiter=CapacityLimiter(1))


def signed_in(http: Request, auth: TokenAuth, token: str) -> JSONResponse:
    """Give a new token to a program, or put it out of reach of scripts for the chat page."""
    if not from_page(http):
        return JSONResponse({"token": token}, headers=PRIVATE)
    # An administrator may have ended this person's access a moment ago.
    try:
        user = auth.describe(token)
    except TokenRefused:
        raise invalid_token() from None
    reply = JSONResponse(user, headers=PRIVATE)
    reply.set_cookie(
        PAGE_COOKIE, token, max_age=int(TOKEN_TIME.total_seconds()), **PAGE_COOKIE_OPTIONS
    )
    return reply


def nobody_there() -> Response:
    # Nobody reads this reply. 499 is what web servers log for a connection the client closed.
    return Response(status_code=499)


def sign_in_router(sign_in: SignInWays, limits: Limits, records: Records) -> APIRouter:
    """Build the addresses for signing in and out."""
    router = APIRouter()
    attempts = SignInLimiter()
    # Apart, so a flood of false passwords cannot keep company users out, or the reverse.
    password_line = SignInLine(limits, attempts)
    company_line = SignInLine(limits)

    @router.post("/auth/login")
    async def login(request: LoginRequest, http: Request):
        checker, request_id = sign_in.get().auth, http.state.request_id
        if not checker.has_local_accounts:
            # The same for every name, so it says nothing about who exists.
            raise HTTPException(status_code=403, detail="local accounts are switched off")
        # An unknown name may be a password typed into the wrong field, so it is not stored.
        user = request.username if checker.knows(request.username) else None
        try:
            async with password_line.place(http, request.username):
                token = await in_own_thread(checker.login, request.username, request.password)
        except GaveUp:
            return nobody_there()
        except LimitExceeded as refused:
            if refused.first:
                status = "busy" if isinstance(refused, LineFull) else "limited"
                await in_own_thread(records.sign_in, user, status, request_id)
            raise too_many("too many sign-in attempts, try again later", refused) from None
        except Argon2Error:
            # The check could not run, for example for lack of memory.
            await in_own_thread(records.sign_in, user, "unavailable", request_id)
            raise unavailable() from None
        # Recorded before replying, so nobody gets a token that the log does not show.
        status = "failed" if token is None else "success"
        await in_own_thread(records.sign_in, user, status, request_id)
        if token is None:
            raise HTTPException(status_code=401, detail="invalid credentials")
        attempts.succeeded(request.username)
        return signed_in(http, checker, token)

    async def company_step(http: Request, ways: SignIn, step) -> Response:
        """Run one step of a company sign-in and send the browser where it should go next.

        The person sees one message for every refusal; the log has the reason.
        """
        request_id = http.state.request_id

        def back(error: str) -> RedirectResponse:
            return RedirectResponse(
                f"{ways.ui_url}?{urlencode({'error': error})}", 303, headers=PRIVATE
            )

        try:
            # Each step may wait for the provider, so each needs a place.
            async with company_line.place(http):
                return await in_own_thread(step)
        except GaveUp:
            return nobody_there()
        except LineFull as refused:
            if refused.first:
                await in_own_thread(records.sign_in, None, "busy", request_id, "company")
            return back("sign_in_unavailable")
        except ProviderUnavailable:
            await in_own_thread(records.anonymous_failure, request_id, "unavailable")
            return back("sign_in_unavailable")
        except SignInRefused as refused:
            if refused.user is None:
                await in_own_thread(
                    records.anonymous_failure, request_id, "failed", refused.reason
                )
            else:
                # The provider confirmed who this is, so nobody can cause these without end.
                user = COMPANY_PREFIX + refused.user
                await in_own_thread(
                    records.sign_in, user, "failed", request_id, "company", refused.reason
                )
            return back("sign_in_failed")

    @router.get(OIDC_PATH + "/start")
    async def company_start(http: Request):
        ways = sign_in.get_company()

        def step():
            address, cookie = ways.company.start()
            reply = RedirectResponse(address, 303, headers=PRIVATE)
            reply.set_cookie(
                OIDC_COOKIE, cookie, max_age=int(SIGN_IN_TIME.total_seconds()), **COOKIE_OPTIONS
            )
            return reply

        return await company_step(http, ways, step)

    @router.get(OIDC_PATH + "/callback")
    async def company_callback(
        http: Request, state: str | None = None, code: str | None = None, error: str | None = None
    ):
        ways = sign_in.get_company()

        def step():
            if error is not None:
                # Anyone can write this value into an address, so its text is not recorded.
                raise SignInRefused("refused_by_provider")
            user, role = ways.company.finish(http.cookies.get(OIDC_COOKIE), state, code)
            try:
                since = ways.company.started_at(http.cookies.get(OIDC_COOKIE))
                ticket = ways.auth.issue_ticket(user, role, since)
            except AccessEnded:
                raise SignInRefused("access_ended", user) from None
            return RedirectResponse(
                f"{ways.ui_url}?{urlencode({'ticket': ticket})}", 303, headers=PRIVATE
            )

        reply = await company_step(http, ways, step)
        # One attempt for each cookie, whatever the result.
        reply.delete_cookie(OIDC_COOKIE, **COOKIE_OPTIONS)
        return reply

    @router.post("/auth/ticket")
    def exchange_ticket(request: TicketRequest, http: Request):
        checker, request_id = sign_in.get_company().auth, http.state.request_id
        since = checker.now()  # Before the ticket is used, so access that ends now still counts.
        try:
            user, role = checker.redeem(request.ticket)
        except ValueError:
            # No limit on bad tickets: it would also refuse people with a good one.
            records.anonymous_failure(request_id, "failed", "invalid_ticket")
            return JSONResponse(
                status_code=401, content={"detail": "invalid or expired ticket"}, headers=PRIVATE
            )
        # Recorded before the token exists, so nobody holds one that the log does not show.
        records.sign_in(COMPANY_PREFIX + user, "success", request_id, "company")
        try:
            token = checker.issue(user, role, since)
        except AccessEnded:
            # Without waiting for the disk a second time: nobody was given anything.
            records.sign_in(
                COMPANY_PREFIX + user, "failed", request_id, "company", "access_ended", wait=False
            )
            return JSONResponse(
                status_code=401, content={"detail": "invalid or expired ticket"}, headers=PRIVATE
            )
        return signed_in(http, checker, token)

    @router.get("/auth/ways")
    def ways():
        """Tell the page which ways to sign in it should offer."""
        found = sign_in.get()
        return {"password": found.auth.has_local_accounts, "company": found.company is not None}

    @router.get("/auth/me")
    def me(http: Request, token: str | None = Depends(sent_token)):
        """Tell the page who is signed in. It asks this first after every reload."""
        auth = sign_in.get().auth
        if token is None:
            # Only somebody who has not signed in yet, so nothing is recorded.
            raise invalid_token()
        return JSONResponse(sign_in.use_token(http, token, auth.describe), headers=PRIVATE)

    @router.post("/auth/logout", status_code=204)
    def logout(http: Request, reply: Response, token: str | None = Depends(sent_token)) -> None:
        # End the token first: if the log then fails, the user is still signed out.
        user = sign_in.use_token(http, token, sign_in.get().auth.logout)
        records.sign_out(user, http.state.request_id)
        if from_page(http):
            reply.delete_cookie(PAGE_COOKIE, **PAGE_COOKIE_OPTIONS)

    return router
