"""Where signed-in tokens and sign-in tickets are kept (docs/08-shared-state-design.md).

The in-memory versions serve one process. A version for several processes has the same methods.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from threading import Lock
from typing import NamedTuple, Protocol


class Entry(NamedTuple):
    """Who a token or ticket was issued to, and when it ends."""

    user: str
    role: str
    expires: datetime


class TokenStore(Protocol):
    """The tokens that are signed in. A token that is not here is refused."""

    def add(self, token_id: str, entry: Entry) -> None: ...

    def find(self, token_id: str) -> Entry | None:
        """Return the entry, or None when it is unknown, removed or expired."""

    def remove(self, token_id: str) -> bool:
        """Forget a token. True for one caller only, however many ask at once."""

    def count(self) -> int:
        """How many tokens are being remembered."""


class TicketStore(Protocol):
    """The sign-in tickets that nobody has used yet."""

    def add(self, ticket: str, entry: Entry) -> None: ...

    def take(self, ticket: str) -> Entry | None:
        """Find and remove in one step, so of many uses at once only one gets the entry."""

    def count(self) -> int:
        """How many tickets are being remembered."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class _Memory:
    """Entries in the memory of one process, lost when it ends."""

    def __init__(self, now: Callable[[], datetime] = _utc_now) -> None:
        self._now = now
        self._entries: dict[str, Entry] = {}
        self._lock = Lock()

    def add(self, key: str, entry: Entry) -> None:
        now = self._now()
        with self._lock:
            # Forget expired entries here, so the list cannot grow without end.
            self._entries = {name: item for name, item in self._entries.items() if item.expires > now}
            self._entries[key] = entry

    def count(self) -> int:
        with self._lock:
            return len(self._entries)

    def _pop(self, key: str) -> Entry | None:
        with self._lock:
            # Removing is the test, so of two uses at once only one succeeds.
            return self._entries.pop(key, None)

    def _unless_expired(self, entry: Entry | None) -> Entry | None:
        return entry if entry is not None and entry.expires > self._now() else None


class InMemoryTokenStore(_Memory):
    def find(self, token_id: str) -> Entry | None:
        with self._lock:
            entry = self._entries.get(token_id)
        return self._unless_expired(entry)

    def remove(self, token_id: str) -> bool:
        return self._pop(token_id) is not None


class InMemoryTicketStore(_Memory):
    def take(self, ticket: str) -> Entry | None:
        return self._unless_expired(self._pop(ticket))
