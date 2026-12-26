"""What the API writes to the audit log."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from time import perf_counter

from fastapi import HTTPException

from src.api.errors import unavailable
from src.core.query_log import AuditLogInUse, QueryLogger
from src.generation.citations import NOT_FOUND


# For each kind of failure that anyone can cause without a known user. A line for each would let
# them fill the disk, and then the service refuses everybody.
LINES_A_MINUTE = 5
_MINUTE = 60


@dataclass(frozen=True)
class Asker:
    """Who asked, and in which request."""

    user: str
    role: str
    request_id: str


class _Failures:
    """One kind of failure without a known user, in the current minute."""

    def __init__(self) -> None:
        self.started = float("-inf")
        self.lines = 0
        # Failures that no line tells of yet.
        self.waiting = 0

    def minute_is_over(self, now: float) -> bool:
        # A clock that was set back must not make a minute last for hours.
        return not 0 <= now - self.started < _MINUTE


class Records:
    """Write each event to the log, or refuse the request when that is not possible."""

    def __init__(self, make_logger: Callable[[], QueryLogger]) -> None:
        self._make_logger = make_logger
        self._logger: QueryLogger | None = None
        self._lock = Lock()
        # By status, reason and method. These are our own codes, so nobody can add kinds without end.
        self._failures: dict[tuple[str, str | None, str], _Failures] = {}
        self._failures_lock = Lock()

    def problem(self) -> str | None:
        """Open the log, so a second process stops at startup and not at its first sign-in."""
        try:
            self._get()
        except AuditLogInUse as error:
            return str(error)  # Ours: it names the setting and never its value.
        except OSError:
            return "QUERY_LOG_PATH cannot be opened for writing"
        return None

    def sign_in(
        self, user, status, request_id, method="local", reason=None, not_logged=0, wait=True
    ) -> None:
        self._write(lambda log: log.record_sign_in(
            user=user, status=status, request_id=request_id, method=method, reason=reason,
            not_logged=not_logged,
        ), wait)

    def anonymous_failure(
        self, request_id: str, status: str, reason: str | None = None, method: str = "company",
        user: str | None = None,
    ) -> None:
        """Record a failure of nobody we know, or only count it in a flood.

        Every line stands for one failure and not_logged for the rest, so together they give
        the exact number. The user belongs to the failure of the line, not to the counted ones.
        """
        with self._failures_lock:
            kind = self._failures.setdefault((status, reason, method), _Failures())
            now = time.time()
            if kind.minute_is_over(now):
                kind.started, kind.lines = now, 0
            # The last line of the minute is kept for write_counts.
            if kind.lines >= LINES_A_MINUTE - 1:
                kind.waiting += 1
                return
            kind.lines += 1
            count, kind.waiting = kind.waiting + 1, 0
        self._write_failures(kind, count, request_id, status, reason, method, user)

    def write_counts(self, stopping: bool = False) -> None:
        """Write the failures that wait for a line, for each kind whose minute is over.

        When stopping, for every kind. What the log refuses is kept for the next line.
        """
        with self._failures_lock:
            kinds = list(self._failures.items())
        for (status, reason, method), kind in kinds:
            with self._failures_lock:
                if not kind.waiting or not (stopping or kind.minute_is_over(time.time())):
                    continue
                # Taken while locked, so no two lines bring the same failures.
                count, kind.waiting = kind.waiting, 0
            try:
                self._write_failures(kind, count, None, status, reason, method)
            except HTTPException:
                continue  # Kept, and there is no request to refuse.

    def _write_failures(
        self, kind: _Failures, count: int, request_id, status, reason, method, user=None
    ) -> None:
        """Write one line for this many failures, or keep them all and raise."""
        try:
            # Without waiting for the disk: nobody was given anything.
            self.sign_in(user, status, request_id, method, reason, not_logged=count - 1, wait=False)
        except HTTPException:
            with self._failures_lock:
                kind.waiting += count
            raise

    def sign_out(self, user, request_id) -> None:
        self._write(lambda log: log.record_sign_out(user=user, request_id=request_id))

    def access_ended(self, admin: str, user: str, tokens: int, tickets: int, request_id) -> None:
        self._write(lambda log: log.record_access_ended(
            admin=admin, user=user, tokens=tokens, tickets=tickets, request_id=request_id,
        ))

    def query(self, asker: Asker, question, matches, answer, status, started, cost=None) -> None:
        """cost carries the token counts of a call that gave no answer."""
        cost = cost or answer
        self._write(lambda log: log.record(
            user=asker.user,
            role=asker.role,
            request_id=asker.request_id,
            removed=answer.dropped if answer else (),
            retrieved=matches,
            left_out=answer.left_out if answer else (),
            citations=list(answer.citations) if answer else [],
            latency_ms=round((perf_counter() - started) * 1000, 3),
            prompt_tokens=cost.prompt_tokens if cost else None,
            completion_tokens=cost.completion_tokens if cost else None,
            status=status,
            question=question,
            answer=answer.text if answer else (NOT_FOUND if status == "not_found" else None),
        ))

    def working(self) -> bool:
        """Whether the log takes records. Not opened yet is fine: startup opens it."""
        with self._lock:
            return self._logger is None or self._logger.is_working()

    def close(self) -> None:
        self.write_counts(stopping=True)
        # A later app lifespan needs a new writer after the old one is closed.
        with self._lock:
            previous, self._logger = self._logger, None
        if previous is not None:
            previous.close()

    def _write(self, use: Callable[[QueryLogger], None], wait: bool = True) -> None:
        """Hand over a record. By default, return only when it is on the disk."""
        try:
            log = self._get()
            use(log)
            if wait:
                log.wait_until_stored()
        except (OSError, RuntimeError):
            raise unavailable() from None

    def _get(self) -> QueryLogger:
        # Create the writer once, even when concurrent requests arrive at startup.
        with self._lock:
            if self._logger is None:
                self._logger = self._make_logger()
            return self._logger
