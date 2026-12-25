"""Limits on request size, sign-in attempts and how much each user can ask (FR-19).

Usage is counted in this process's memory. The service runs as a single worker, so the
counts are complete, but a restart sets them back to zero.
"""

import asyncio
import math
import os
import time
from collections import Counter, defaultdict, deque
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from threading import Lock
from uuid import uuid4

from fastapi import Request

# FR-19 fixes this at 64 KB. A question and its JSON wrapping need far less.
MAX_BODY_BYTES = 64 * 1024
# How long a body may take to arrive, unless LIMIT_REQUEST_BODY_SECONDS says otherwise.
BODY_SECONDS = 10

# Charged when the provider does not say how many tokens it used. Counting nothing would
# let a provider that stops reporting switch the daily limits off.
UNREPORTED_TOKENS = 5_000

# Stops password guessing: at most 960 guesses a day for one name. The cost is that someone
# who knows a colleague's name can keep them from signing in, which a lower number eases.
MAX_FAILED_SIGN_INS = 10
SIGN_IN_WINDOW = 15 * 60

_MINUTE = 60
_DAY = 86_400


class RequestId:
    """Give every request its own ID, for finding one person's problem in the log.

    A caller's own ID is ignored, so nobody can make two events look like one.
    """

    def __init__(self, app) -> None:
        self._app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        request_id = uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", []), (b"x-request-id", request_id.encode())]
                message = {**message, "headers": headers}
            await send(message)

        await self._app(scope, receive, send_with_id)


class BodyLimit:
    """Refuse a request body that is too large or too slow before the service sees any of it.

    The body is collected here first. It is small by definition, and waiting for a slow
    sender here holds no worker thread.
    """

    def __init__(self, app, seconds: int = BODY_SECONDS) -> None:
        self._app = app
        self._seconds = seconds

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        # One time for the whole body, so a byte now and then does not buy more of it.
        end = asyncio.get_running_loop().time() + self._seconds
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            await self._refuse(send, 413, "request too large")
            return

        # Count what arrives as well: the size can be missing or wrong.
        body = bytearray()
        more = True
        while more:
            try:
                async with asyncio.timeout_at(end):
                    message = await receive()
            except TimeoutError:
                await self._refuse(send, 408, "request took too long")
                return
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            if len(body) > MAX_BODY_BYTES:
                await self._refuse(send, 413, "request too large")
                return
            more = message.get("more_body", False)

        delivered = False

        async def replay():
            nonlocal delivered
            if delivered:
                return await receive()  # Only a disconnect can follow.
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self._app(scope, replay, send)

    @staticmethod
    async def _refuse(send, status: int, detail: str) -> None:
        content = b'{"detail":"%s"}' % detail.encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(content)).encode()),
                # The rest of the body is never read, so this connection cannot be reused.
                (b"connection", b"close"),
            ],
        })
        await send({"type": "http.response.body", "body": content})


@dataclass(frozen=True)
class Limits:
    per_minute: int = 20
    at_once_per_user: int = 2
    # Each question holds a thread of its own while the model answers. Those threads are
    # separate from the ones sign-in uses, so this may be raised if the memory allows it.
    at_once: int = 20
    tokens_per_day_per_user: int = 200_000
    tokens_per_day: int = 5_000_000
    # For each way to sign in: how many people may wait for a place, and for how long. The
    # time also bounds how long people who wait can hold up a shutdown.
    sign_ins_waiting: int = 500
    sign_in_wait_seconds: int = 10
    # Only until the body has arrived. Answering it does not count.
    request_body_seconds: int = BODY_SECONDS

    @classmethod
    def from_env(cls) -> "Limits":
        """Read the LIMIT_* settings. A wrong value stops startup instead of being ignored."""
        settings = {
            "per_minute": "LIMIT_QUESTIONS_PER_MINUTE",
            "at_once_per_user": "LIMIT_QUESTIONS_AT_ONCE_PER_USER",
            "at_once": "LIMIT_QUESTIONS_AT_ONCE",
            "tokens_per_day_per_user": "LIMIT_TOKENS_PER_DAY_PER_USER",
            "tokens_per_day": "LIMIT_TOKENS_PER_DAY",
            "sign_ins_waiting": "LIMIT_SIGN_INS_WAITING",
            "sign_in_wait_seconds": "LIMIT_SIGN_IN_WAIT_SECONDS",
            "request_body_seconds": "LIMIT_REQUEST_BODY_SECONDS",
        }
        values = {}
        for field, name in settings.items():
            raw = os.environ.get(name)
            if raw is None:
                continue
            if not (raw.isascii() and raw.isdigit() and int(raw) > 0):
                raise ValueError(f"{name} must be a whole number above 0")
            values[field] = int(raw)
        return cls(**values)


class LimitExceeded(Exception):
    def __init__(self, retry_after: float, first: bool) -> None:
        super().__init__("Usage limit reached")
        # Whole seconds, rounded up, so a client that waits this long is not refused again.
        self.retry_after = max(1, math.ceil(retry_after))
        # True for a user's first refusal in a minute. Logging only those keeps a script
        # that ignores refusals from filling the disk.
        self.first = first


class LineFull(LimitExceeded):
    """Too many people are signing in. It says nothing about the person who was refused."""


class GaveUp(Exception):
    """The person closed the connection while waiting."""


# For each way to sign in. A password check is slow, and so is a company's provider.
MAX_SIGN_INS_AT_ONCE = 16


class SignInLimiter:
    """Limit failed sign-ins per name. Unknown names count too, so a reply reveals nothing."""

    def __init__(self, *, clock=time.time) -> None:
        self._clock = clock
        self._lock = Lock()
        self._attempts: dict[str, deque[float]] = {}
        self._last_logged: dict[str, float] = {}
        self._swept = float("-inf")

    def attempt(self, name: str) -> None:
        """Count an attempt before the password is checked, or raise LimitExceeded.

        Counting first means many guesses sent at the same moment cannot all get through.
        """
        with self._lock:
            now = self._clock()
            self._sweep(now)
            self._require_attempt(name, now)
            self._attempts.setdefault(name, deque()).append(now)

    def check(self, name: str, waiting: int) -> None:
        """Raise LimitExceeded if this name has no attempt left. Counts nothing.

        Its tries that still wait in the line will each need an attempt, so they count here.
        """
        with self._lock:
            self._require_attempt(name, self._clock(), waiting)

    def _require_attempt(self, name: str, now: float, waiting: int = 0) -> None:
        attempts = self._attempts.get(name, deque())
        while attempts and now - attempts[0] >= SIGN_IN_WINDOW:
            attempts.popleft()
        if len(attempts) + waiting < MAX_FAILED_SIGN_INS:
            return
        first = now - self._last_logged.get(name, float("-inf")) >= _MINUTE
        if first:
            self._last_logged[name] = now
        # Tries that only wait may still succeed, so then it makes sense to ask again soon.
        used_up = len(attempts) >= MAX_FAILED_SIGN_INS
        raise LimitExceeded(SIGN_IN_WINDOW - (now - attempts[0]) if used_up else 1, first)

    def succeeded(self, name: str) -> None:
        with self._lock:
            self._attempts.pop(name, None)

    def _sweep(self, now: float) -> None:
        # Anyone can send any name, so names nobody tried lately must not stay in memory.
        if now - self._swept < _MINUTE:
            return
        self._swept = now
        for name, attempts in list(self._attempts.items()):
            if not attempts or now - attempts[-1] >= SIGN_IN_WINDOW:
                del self._attempts[name]
        for name, logged in list(self._last_logged.items()):
            if now - logged >= _MINUTE:
                del self._last_logged[name]


class SignInLine:
    """The places for one way to sign in, and the line of people waiting for one.

    Used on the event loop only. So it needs no lock, and a person who waits holds no thread.
    """

    def __init__(
        self, limits: Limits, attempts: SignInLimiter | None = None, *, clock=time.time
    ) -> None:
        self._limits = limits
        self._attempts = attempts
        self._clock = clock
        self._inside = 0
        self._line: deque[asyncio.Future] = deque()
        # How many tries of each name are in the line.
        self._waiting: Counter[str] = Counter()
        self._logged = float("-inf")

    @asynccontextmanager
    async def place(self, request: Request, name: str | None = None) -> AsyncIterator[None]:
        """Wait for a place and hold it. With a name, use up one of its attempts.

        Raises LineFull when the line is full or the wait too long, LimitExceeded when the
        name has no attempt left, and GaveUp when the person has gone.
        """
        if name is None:
            await self._enter(request)
        else:
            # Before joining, so one guesser cannot fill the line with one name.
            self._attempts.check(name, self._waiting[name])
            self._waiting[name] += 1
            try:
                await self._enter(request)
            finally:
                self._waiting[name] -= 1
                if not self._waiting[name]:
                    del self._waiting[name]
        try:
            if name is not None:
                # Only now, so being turned away does not use up one of the ten attempts.
                self._attempts.attempt(name)
            yield
        finally:
            self._leave()

    async def _enter(self, request: Request) -> None:
        if self._inside < MAX_SIGN_INS_AT_ONCE and not self._line:
            self._inside += 1
            return
        if len(self._line) >= self._limits.sign_ins_waiting:
            raise self._full()
        turn = asyncio.get_running_loop().create_future()
        self._line.append(turn)
        gone = asyncio.ensure_future(_closed(request))
        entered = False
        try:
            await asyncio.wait(
                {turn, gone}, timeout=self._limits.sign_in_wait_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if gone.done():
                raise GaveUp
            if not turn.done():
                raise self._full()
            entered = True
        finally:
            gone.cancel()
            if not entered:
                # The turn can come at the very moment that the person leaves.
                if turn.done():
                    self._leave()
                else:
                    self._line.remove(turn)

    def _leave(self) -> None:
        """Hand the place to the first person in the line, or free it."""
        if self._line:
            self._line.popleft().set_result(None)
        else:
            self._inside -= 1

    def _full(self) -> LineFull:
        now = self._clock()
        first = now - self._logged >= _MINUTE
        if first:
            self._logged = now
        return LineFull(1, first)


async def _closed(request: Request) -> None:
    """Return when the other side has closed the connection."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


class _Usage:
    def __init__(self) -> None:
        self.tokens = 0

    def add(self, prompt_tokens: int | None, completion_tokens: int | None) -> None:
        if prompt_tokens is None or completion_tokens is None:
            self.tokens += UNREPORTED_TOKENS
        else:
            self.tokens += prompt_tokens + completion_tokens


class UsageLimiter:
    """Decide whether a user may ask now, and count what each question used."""

    def __init__(self, limits: Limits, *, clock=time.time) -> None:
        self._limits = limits
        self._clock = clock
        # One lock for every count, so two requests cannot both take the last place.
        self._lock = Lock()
        self._recent: dict[str, deque[float]] = defaultdict(deque)
        self._active: dict[str, int] = defaultdict(int)
        self._last_logged: dict[str, float] = {}
        self._day = 0
        self._tokens: dict[str, int] = defaultdict(int)

    @contextmanager
    def question(self, user: str) -> Iterator[_Usage]:
        """Hold a place while one question is answered, or raise LimitExceeded."""
        self._enter(user)
        usage = _Usage()
        try:
            yield usage
        finally:
            with self._lock:
                self._active[user] -= 1
                self._start_day(self._clock())
                self._tokens[user] += usage.tokens

    def _enter(self, user: str) -> None:
        with self._lock:
            now = self._clock()
            wait = self._wait(user, now)
            if wait is not None:
                first = now - self._last_logged.get(user, float("-inf")) >= _MINUTE
                if first:
                    self._last_logged[user] = now
                raise LimitExceeded(wait, first)
            self._recent[user].append(now)
            self._active[user] += 1

    def _wait(self, user: str, now: float) -> float | None:
        """Return the seconds until asking makes sense again, or None if it is allowed."""
        self._start_day(now)
        if (
            self._tokens[user] >= self._limits.tokens_per_day_per_user
            or sum(self._tokens.values()) >= self._limits.tokens_per_day
        ):
            return _DAY - now % _DAY

        recent = self._recent[user]
        while recent and now - recent[0] >= _MINUTE:
            recent.popleft()
        if len(recent) >= self._limits.per_minute:
            return _MINUTE - (now - recent[0])

        if (
            self._active[user] >= self._limits.at_once_per_user
            or sum(self._active.values()) >= self._limits.at_once
        ):
            return 1
        return None

    def _start_day(self, now: float) -> None:
        # Days follow UTC, like the query log's daily files.
        day = int(now // _DAY)
        if day != self._day:
            self._day = day
            self._tokens.clear()
