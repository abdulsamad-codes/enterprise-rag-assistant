"""What the API writes to the audit log."""

from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from time import perf_counter

from src.api.errors import unavailable
from src.core.query_log import AuditLogInUse, QueryLogger
from src.generation.citations import NOT_FOUND


@dataclass(frozen=True)
class Asker:
    """Who asked, and in which request."""

    user: str
    role: str
    request_id: str


class Records:
    """Write each event to the log, or refuse the request when that is not possible."""

    def __init__(self, make_logger: Callable[[], QueryLogger]) -> None:
        self._make_logger = make_logger
        self._logger: QueryLogger | None = None
        self._lock = Lock()

    def problem(self) -> str | None:
        """Open the log, so a second process stops at startup and not at its first sign-in."""
        try:
            self._get()
        except AuditLogInUse as error:
            return str(error)  # Ours: it names the setting and never its value.
        except OSError:
            return "QUERY_LOG_PATH cannot be opened for writing"
        return None

    def sign_in(self, user, status, request_id, method="local", reason=None) -> None:
        self._write(lambda log: log.record_sign_in(
            user=user, status=status, request_id=request_id, method=method, reason=reason
        ))

    def sign_out(self, user, request_id) -> None:
        self._write(lambda log: log.record_sign_out(user=user, request_id=request_id))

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
        # A later app lifespan needs a new writer after the old one is closed.
        with self._lock:
            previous, self._logger = self._logger, None
        if previous is not None:
            previous.close()

    def _write(self, use: Callable[[QueryLogger], None]) -> None:
        try:
            use(self._get())
        except (OSError, RuntimeError):
            raise unavailable() from None

    def _get(self) -> QueryLogger:
        # Create the writer once, even when concurrent requests arrive at startup.
        with self._lock:
            if self._logger is None:
                self._logger = self._make_logger()
            return self._logger
