"""Limits on request size and on how much each user can ask (FR-19).

Usage is counted in this process's memory. The service runs as a single worker, so the
counts are complete, but a restart sets them back to zero.
"""

import math
import os
import time
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock

# FR-19 fixes this at 64 KB. A question and its JSON wrapping need far less.
MAX_BODY_BYTES = 64 * 1024

# Charged when the provider does not say how many tokens it used. Counting nothing would
# let a provider that stops reporting switch the daily limits off.
UNREPORTED_TOKENS = 5_000

_MINUTE = 60
_DAY = 86_400


class BodyLimit:
    """Refuse a request body over the limit before the rest of the service sees any of it.

    The body is collected here first. It is small by definition, and waiting for a slow
    sender here holds no worker thread.
    """

    def __init__(self, app) -> None:
        self._app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            await self._refuse(send)
            return

        # Count what arrives as well: the size can be missing or wrong.
        body = bytearray()
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            if len(body) > MAX_BODY_BYTES:
                await self._refuse(send)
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
    async def _refuse(send) -> None:
        content = b'{"detail":"request too large"}'
        await send({
            "type": "http.response.start",
            "status": 413,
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
    # Each question holds one of the server's 40 worker threads while the model answers.
    # Staying well below 40 keeps sign-in and health checks responsive.
    at_once: int = 20
    tokens_per_day_per_user: int = 200_000
    tokens_per_day: int = 5_000_000

    @classmethod
    def from_env(cls) -> "Limits":
        """Read the LIMIT_* settings. A wrong value stops startup instead of being ignored."""
        settings = {
            "per_minute": "LIMIT_QUESTIONS_PER_MINUTE",
            "at_once_per_user": "LIMIT_QUESTIONS_AT_ONCE_PER_USER",
            "at_once": "LIMIT_QUESTIONS_AT_ONCE",
            "tokens_per_day_per_user": "LIMIT_TOKENS_PER_DAY_PER_USER",
            "tokens_per_day": "LIMIT_TOKENS_PER_DAY",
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
