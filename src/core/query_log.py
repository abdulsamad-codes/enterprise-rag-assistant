"""Asynchronous, privacy-conscious JSONL query logging."""

import json
import logging
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from queue import Full, Queue
from threading import Lock, Thread
from datetime import datetime, timezone


class _QueryFileHandler(TimedRotatingFileHandler):
    def handleError(self, _record):
        # The default handler can print the log record, including opted-in content.
        raise RuntimeError("Query log write failed") from None


class QueryLogger:
    def __init__(self, path: str | Path, content_logging: bool = False) -> None:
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
            event = self._queue.get()
            if event is None:
                break
            try:
                message = json.dumps(event, ensure_ascii=True, allow_nan=False)
                record = logging.LogRecord("query", logging.INFO, "", 0, message, (), None)
                self._handler.handle(record)
            except Exception:
                # Surface failures to later requests without printing sensitive records.
                with self._lock:
                    self._failed = True

    def close(self) -> None:
        # Stop accepting events before enqueueing the sentinel, then drain the queue.
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._queue.put(None)
        self._worker.join()
        self._handler.close()
