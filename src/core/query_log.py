"""Asynchronous, privacy-conscious JSONL query logging."""

import json
import logging
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Lock, Thread
from datetime import datetime, timezone


class _QueryFileHandler(TimedRotatingFileHandler):
    def handleError(self, _record):
        # The default handler can print the log record, including opted-in content.
        raise RuntimeError("Query log write failed") from None


class QueryLogger:
    def __init__(
        self, path: str | Path, content_logging: bool = False, retry_delay: float = 0.5
    ) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handler = _QueryFileHandler(
            path, when="midnight", backupCount=7, utc=True, encoding="utf-8"
        )
        self._handler.setFormatter(logging.Formatter("%(message)s"))
        self._content_logging = content_logging
        # Bound memory use if the disk cannot keep up with requests.
        self._queue: Queue[dict | None] = Queue(maxsize=1024)
        self._lock = Lock()
        self._closed = False
        self._failed = False
        # How long the writer waits before trying a failed event again. Only ever reached
        # while a write is failing, so it costs nothing on the healthy path.
        self._retry_delay = retry_delay
        # The event a failed write is holding on to. At most one, because record() refuses
        # while _failed is set, so nothing new can arrive behind it.
        self._pending: dict | None = None
        self._worker = Thread(target=self._write, name="query-log", daemon=True)
        self._worker.start()

    def record(
        self, *, role: str, retrieved: list[tuple[str, float]], citations: list[str],
        latency_ms: float, status: str, prompt_tokens: int | None = None,
        completion_tokens: int | None = None, question: str | None = None,
        answer: str | None = None,
    ) -> None:
        # Remove control characters before truncation so a role cannot forge log lines.
        safe_role = "".join(char if char.isprintable() else "_" for char in role)[:64]
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "role": safe_role,
            "retrieved": [{"chunk_id": chunk_id, "score": score} for chunk_id, score in retrieved],
            "citations": list(citations),
            "latency_ms": latency_ms,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "status": status,
        }
        if self._content_logging:
            event.update(question=question, answer=answer)

        with self._lock:
            if self._closed or self._failed:
                raise RuntimeError("Query log unavailable")
            try:
                self._queue.put_nowait(event)
            except Full:
                raise RuntimeError("Query log unavailable") from None

    def _write(self) -> None:
        while True:
            if self._pending is None:
                event = self._queue.get()
                if event is None:
                    break
            else:
                # A write is failing. Wait for the retry interval rather than blocking on
                # the queue, because nothing can arrive while record() is refusing: waiting
                # for an event that cannot come is how a transient failure became permanent.
                # close() enqueues the sentinel, so a shutdown is seen on this path too.
                try:
                    event = self._queue.get(timeout=self._retry_delay)
                except Empty:
                    event = self._pending
                else:
                    if event is None:
                        # Drop the pending event rather than make shutdown wait for a disk
                        # that may never return.
                        break

            if self._emit(event):
                # A write got through, so whatever was wrong is no longer wrong. Clearing
                # here, in the one place that proves the handler works, is what makes the
                # recovery real rather than a guess about elapsed time.
                with self._lock:
                    self._pending = None
                    self._failed = False
            else:
                # Keep the event. It is the record of a query the service refused *because*
                # it could not be logged, which is precisely the one worth not losing.
                with self._lock:
                    self._pending = event
                    self._failed = True

    def _emit(self, event: dict) -> bool:
        """Write one event, reporting success rather than raising: the caller is a thread."""
        try:
            message = json.dumps(event, ensure_ascii=True, allow_nan=False)
            record = logging.LogRecord("query", logging.INFO, "", 0, message, (), None)
            self._handler.handle(record)
        except Exception:
            # Never re-raised and never printed: the record may hold opted-in content, and
            # a dead writer thread would fail every later request silently.
            return False
        return True

    def close(self, timeout: float = 5.0) -> None:
        # Stop accepting events before enqueueing the sentinel, then drain the queue.
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._queue.put(None)
        # Bounded, because the writer may be retrying against a disk that is not coming
        # back. The worker is a daemon thread, so one left running cannot hold the process
        # open; waiting on it forever can. Events still queued at that point are lost,
        # which they were in any case: the disk that would have taken them is broken.
        self._worker.join(timeout)
        if not self._worker.is_alive():
            # Only safe once the writer has stopped. Closing the handler under a live
            # writer would race its next emit.
            self._handler.close()
