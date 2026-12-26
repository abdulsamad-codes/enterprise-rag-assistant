"""Asynchronous, privacy-conscious audit log: one JSON object per line.

Each line carries a hash of the line before it, so a changed, removed or reordered line
breaks the chain and verify_log reports it. This shows tampering but cannot prevent it:
someone who can write the file can also rebuild the chain. The full protection is a copy in
the customer's own monitoring system, which can read these files as they are.
"""

import hashlib
import json
import logging
import os
import re
import stat
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Lock, Thread
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from src.core.config import ACCESS_RULES
from src.core.file_lock import FileInUse, FileLock, owner_only
from src.ingestion.departments import department_for


# Enough to look back over the longest possible last line.
_TAIL_BYTES = 1_000_000

# The model writes the citations that get removed. Only text shaped like a chunk ID is
# stored, because anything else could be part of a document, a question or an answer.
_CHUNK_ID = re.compile(r"[A-Za-z0-9._/-]{1,200}#[0-9]{3,6}")
# A name may also hold spaces and other letters, and then a sentence can have this shape.
_PAGE_CHUNK_ID = re.compile(r"([^#]{1,200}\.(?:md|pdf))#[0-9]{3,6}", re.IGNORECASE)
_MAX_REMOVED = 20

# Seconds before the daily change is tried again while another program has the file open. Each
# try closes the file and opens it again, so not with every record.
_CHANGE_PAUSE = 60

# The event that says an unfinished last line was removed.
_REPAIRED = "log_repaired"


def _hash(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest()


def log_files(path: str | Path) -> list[Path]:
    """Return the log's files, oldest first: the dated older ones, then the current one."""
    path = Path(path)
    # Only the names that the daily change gives. A copy such as "queries.jsonl.bak" is not ours.
    dated = re.compile(re.escape(path.name) + r"\.[0-9]{4}-[0-9]{2}-[0-9]{2}")
    older = sorted(file for file in path.parent.glob("*") if dated.fullmatch(file.name))
    return older + ([path] if path.is_file() else [])


def verify_log(paths: list[Path]) -> tuple[int, str | None]:
    """Check the chain over these files, oldest first.

    Returns the number of good records and the first problem, or None. The first line has
    nothing before it to compare with, because older files are deleted after a while. The
    last line is only covered once another follows it.
    """
    count, previous = 0, None
    for path in paths:
        for number, line in enumerate(Path(path).read_bytes().splitlines(), start=1):
            place = f"{Path(path).name}, line {number}"
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):  # The second one for a line nested very deeply.
                return count, f"{place} is not a valid record"
            if not isinstance(record, dict):
                return count, f"{place} is not a valid record"
            if previous is not None and record.get("previous") != previous:
                return count, f"the record before {place} was changed or removed"
            previous = _hash(line)
            count += 1
    return count, None


def log_period(paths: list[Path]) -> tuple[str, str]:
    """Return the time of the first and the last record over these files, oldest first.

    Records removed at the end break nothing in the chain, but the last time is then too old.
    """
    rows = [row for path in paths for row in Path(path).read_bytes().splitlines()]
    return _time_of(rows[0]), _time_of(rows[-1])


def count_repairs(paths: list[Path]) -> int:
    """Return how often a start removed an unfinished last line. For files that verify_log passed."""
    rows = (json.loads(row) for path in paths for row in Path(path).read_bytes().splitlines())
    return sum(row.get("event") == _REPAIRED for row in rows)


def _repair(path: Path) -> int:
    """Remove a last line that a crash cut short. Returns how many bytes were removed.

    Every line is written with its line end, so only a missing one shows that writing stopped
    halfway. Anything else that looks wrong stays as it is, for verify_log to report.
    """
    if not path.is_file():
        return 0
    before = path.stat()
    with path.open("r+b") as stream:
        start = max(0, before.st_size - _TAIL_BYTES)
        stream.seek(start)
        tail = stream.read()
        piece = tail[tail.rfind(b"\n") + 1:]
        if not piece:
            return 0
        # Longer than any record of ours, so no crash of ours made it.
        not_ours = start > 0 and len(piece) == len(tail)
        if not_ours or _is_record(piece):
            # Only the line end is missing. The line stays, and the next one starts below it.
            stream.write(b"\n")
            removed = 0
        else:
            stream.truncate(before.st_size - len(piece))
            removed = len(piece)
    # The daily change goes by this time. With today's, yesterday's file would get today's lines.
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    return removed


def _is_record(line: bytes) -> bool:
    try:
        return isinstance(json.loads(line), dict)
    except (ValueError, RecursionError):
        return False


def _time_of(line: bytes) -> str:
    # Written again by us and never copied: whoever can write the file chooses this text, and a
    # terminal obeys some characters.
    try:
        moment = datetime.fromisoformat(json.loads(line)["timestamp"])
        if moment.tzinfo is None:
            return "unknown"
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S UTC")
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return "unknown"


def _may_be_logged(citation: str) -> bool:
    """Tell whether a removed citation is a chunk ID and not other text from the model."""
    if _CHUNK_ID.fullmatch(citation):
        return True
    page = _PAGE_CHUNK_ID.fullmatch(citation)
    if page is None:
        return False
    try:
        # Only a path that one of our rules covers, so most sentences are left out.
        department_for(page[1])
    except ValueError:
        return False
    return True


class AuditLogInUse(RuntimeError):
    """Another process, or another part of this one, is writing this log."""

    def __init__(self) -> None:
        super().__init__(
            "QUERY_LOG_PATH is in use by another process: stop that one, or give each process "
            "a file of its own"
        )


@runtime_checkable
class AuditLog(Protocol):
    """Where sign-ins and questions are recorded. QueryLogger is the version in use.

    Every method that records raises RuntimeError when the record cannot be accepted.
    """

    def record(self, **event) -> None: ...

    def record_sign_in(self, **event) -> None: ...

    def record_sign_out(self, **event) -> None: ...

    def record_access_ended(self, **event) -> None: ...

    def is_working(self) -> bool:
        """Whether a record would be accepted now. Writes nothing."""
        ...

    def close(self) -> None: ...


class _QueryFileHandler(TimedRotatingFileHandler):
    """Writes each line whole or not at all, and a new file each day."""

    # Where the line that is being written starts. Still set after a write that failed.
    _line_start: int | None = None
    # Not before this time is a daily change that failed tried again.
    _next_change = 0

    def _open(self):
        # Also called for the new file of each day. Without a buffer: one would keep the rest of
        # a failed line and write it later, behind our back.
        return open(self.baseFilename, "ab", buffering=0, opener=owner_only)

    def emit(self, record):
        """Write one line, or raise. The usual emit prints the record, which may hold a question."""
        rest = (self.format(record) + "\n").encode("ascii")
        # Before the daily change, or the piece would move into yesterday's file.
        self._remove_piece()
        if self.shouldRollover(record):
            self.doRollover()
        if self.stream is None:  # The daily change closed it. Fails if there is no new file.
            self.stream = self._open()
        self._line_start = os.fstat(self.stream.fileno()).st_size
        try:
            while rest:
                # The system may take only a part, for example the last free space on a disk.
                written = self.stream.write(rest)
                if not written:
                    raise OSError("nothing was written")
                rest = rest[written:]
        except OSError:
            # Now, because the service may be stopped before the next try.
            self._remove_piece()
            raise
        self._line_start = None

    def doRollover(self):
        """Start the file of a new day, or go on in the old one if it cannot be renamed.

        Python's own version raises then, and every sign-in and question would be refused until
        the other program lets go. Which file a record is in matters less than the record.
        """
        now = int(time.time())
        if now < self._next_change:
            return
        started = time.gmtime(self.rolloverAt - self.interval)
        dated = f"{self.baseFilename}.{time.strftime(self.suffix, started)}"
        # A file that already has the name is never overwritten. Two days then share a file.
        if not os.path.exists(dated):
            # Windows does not rename a file that we have open ourselves.
            if self.stream is not None:
                self.stream.close()
                self.stream = None
            try:
                os.rename(self.baseFilename, dated)
            except OSError:
                self._next_change = now + _CHANGE_PAUSE
                return
        # Before anything else can fail, or the next change would never come.
        self.rolloverAt = self.computeRollover(now)
        for old in self.getFilesToDelete():
            try:
                os.remove(old)
            except OSError:
                pass  # Also in use. The next daily change finds it again.

    def _remove_piece(self) -> None:
        """Cut off what a failed write left behind, and nothing that anybody else wrote."""
        if self._line_start is None:
            return
        # Never when the file is shorter: truncate would then fill it up with zeros.
        if os.fstat(self.stream.fileno()).st_size > self._line_start:
            self.stream.truncate(self._line_start)
        self._line_start = None


class QueryLogger:
    def __init__(
        self, path: str | Path, content_logging: bool = False, retry_delay: float = 0.5
    ) -> None:
        path = Path(path)
        # Only a folder made here is closed to others. One that exists may be shared.
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Taken before anything is read or repaired, because another writer may be in the
        # middle of a line. On a file of its own: the daily change renames the log, and on
        # Windows a locked file cannot be renamed or read. The dot in front keeps it out of
        # log_files, which verify-log reads.
        try:
            self._file_lock = FileLock(path.with_name(f".{path.name}.lock"))
        except FileInUse:
            raise AuditLogInUse() from None
        try:
            removed = self._open(path)
        except BaseException:
            self._file_lock.release()
            raise
        self._content_logging = content_logging
        # Bound memory use if the disk cannot keep up with requests.
        self._queue: Queue[str | None] = Queue(maxsize=1024)
        self._lock = Lock()
        self._closed = False
        self._failed = False
        # How long the writer waits before trying a failed event again. Only ever reached
        # while a write is failing, so it costs nothing on the healthy path.
        self._retry_delay = retry_delay
        # The event a failed write is holding on to. At most one, because record() refuses
        # while _failed is set, so nothing new can arrive behind it.
        self._pending: str | None = None
        self._worker = Thread(target=self._run, name="query-log", daemon=True)
        self._worker.start()
        if removed:
            # Not in silence: somebody can also cut off the end on purpose.
            self._add({"event": _REPAIRED, "removed_bytes": removed})

    def _open(self, path: Path) -> int:
        """Open the log and return how many bytes of an unfinished line were removed."""
        self._close_to_others(log_files(path))
        removed = _repair(path)
        # Read before the file is opened for writing, so a restart continues the chain.
        self._previous = self._last_line(path)
        self._handler = _QueryFileHandler(
            path, when="midnight", backupCount=7, utc=True
        )
        self._handler.setFormatter(logging.Formatter("%(message)s"))
        return removed

    @staticmethod
    def _close_to_others(files: list[Path]) -> None:
        """Repair the files of earlier versions, which everyone on the computer could read."""
        if os.name == "nt":
            return  # No such rights there: the administrator restricts the folder.
        for file in files:
            if stat.S_IMODE(file.stat().st_mode) != 0o600:
                file.chmod(0o600)

    @staticmethod
    def _last_line(path: Path) -> str | None:
        """Return the hash of the last line written."""
        for file in reversed(log_files(path)):
            with file.open("rb") as stream:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - _TAIL_BYTES))
                tail = stream.read()
            if tail.strip():
                return _hash(tail.splitlines()[-1])
        return None

    @staticmethod
    def _safe(value: str | None) -> str | None:
        # Remove control characters before truncation so a value cannot forge log lines.
        if value is None:
            return None
        return "".join(char if char.isprintable() else "_" for char in value)[:64]

    def record_sign_in(
        self, *, user: str | None, status: str, request_id: str | None, method: str = "local",
        reason: str | None = None, not_logged: int = 0,
    ) -> None:
        """Record an attempt to sign in. An unknown name is passed as None, never as typed.

        The reason is one of our own codes, never text from the request or the provider.
        not_logged counts earlier failures of this kind that got no line of their own. A line
        that is written only to bring this number belongs to no request.
        """
        event = {
            "event": "sign_in",
            "request_id": request_id,
            "user": self._safe(user),
            "status": status,
            "method": method,
            "reason": reason,
        }
        if not_logged:
            event["not_logged"] = not_logged
        self._add(event)

    def record_sign_out(self, *, user: str, request_id: str) -> None:
        """Record that a user ended a token."""
        self._add({
            "event": "sign_out",
            "request_id": request_id,
            "user": self._safe(user),
            "status": "success",
        })

    def record_access_ended(
        self, *, admin: str, user: str, tokens: int, tickets: int, request_id: str
    ) -> None:
        """Record that an administrator ended all sign-ins of one person."""
        self._add({
            "event": "access_ended",
            "request_id": request_id,
            "admin": self._safe(admin),
            "user": self._safe(user),
            "tokens": tokens,
            "tickets": tickets,
        })

    def record(
        self, *, role: str, retrieved: list[tuple[str, float]], citations: list[str],
        latency_ms: float, status: str, prompt_tokens: int | None = None,
        completion_tokens: int | None = None, question: str | None = None,
        answer: str | None = None, user: str | None = None, request_id: str | None = None,
        removed: tuple[str, ...] = (), left_out: tuple[str, ...] = (),
    ) -> None:
        """Record one question. left_out names the retrieved chunks that were too large to send."""
        shown = [item for item in removed if _may_be_logged(item)][:_MAX_REMOVED]
        event = {
            "event": "question",
            "request_id": request_id,
            "user": self._safe(user),
            "role": self._safe(role),
            # With every question, because a record from the start is deleted after some days.
            "access_rules": ACCESS_RULES,
            "retrieved": [{"chunk_id": chunk_id, "score": score} for chunk_id, score in retrieved],
            "left_out": list(left_out),
            "citations": list(citations),
            "removed_citations": shown,
            "removed_other": len(removed) - len(shown),
            "latency_ms": latency_ms,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "status": status,
        }
        if self._content_logging:
            event.update(question=question, answer=answer)
        self._add(event)

    def _add(self, event: dict) -> None:
        try:
            # Turned into text here and not by the writer. A record that cannot be written then
            # stops only its own request. The writer would take it for a broken disk, keep trying
            # and refuse everybody.
            text = json.dumps(
                {"timestamp": datetime.now(timezone.utc).isoformat(), **event},
                ensure_ascii=True, allow_nan=False,
            )
        except Exception:
            # The message could quote the record, which may hold opted-in content.
            raise RuntimeError("Query log record cannot be written") from None
        with self._lock:
            if self._closed or self._failed:
                raise RuntimeError("Query log unavailable")
            try:
                self._queue.put_nowait(text)
            except Full:
                raise RuntimeError("Query log unavailable") from None

    def is_working(self) -> bool:
        """Whether a record would be accepted now. A full disk shows after the first failed write."""
        with self._lock:
            return not (self._closed or self._failed)

    def _run(self) -> None:
        try:
            self._write()
        finally:
            # By the writer itself, so the file is never free while it can still write.
            try:
                self._handler.close()
            finally:
                self._file_lock.release()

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

    def _emit(self, event: str) -> bool:
        """Write one event, reporting success rather than raising: the caller is a thread."""
        try:
            # Added at the last moment, because only now is the line before this one known.
            message = f'{event[:-1]}, "previous": {json.dumps(self._previous)}}}'
            record = logging.LogRecord("query", logging.INFO, "", 0, message, (), None)
            self._handler.handle(record)
        except Exception:
            # Never re-raised and never printed: the record may hold opted-in content, and
            # a dead writer thread would fail every later request silently.
            return False
        # Moved on only after a successful write, so a retry links to the same line.
        self._previous = _hash(message.encode("ascii"))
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
        # The writer closes the file and gives up the lock when it stops.
        self._worker.join(timeout)
