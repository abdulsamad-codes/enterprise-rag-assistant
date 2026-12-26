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
    # When this person began to sign in. Without it, nothing is accepted once their access ended.
    since: datetime | None = None


class AccessEnded(ValueError):
    """An administrator ended this person's access after this sign-in began."""


class TokenStore(Protocol):
    """The tokens that are signed in. A token that is not here is refused."""

    def add(self, token_id: str, entry: Entry) -> None:
        """Keep a token, or raise AccessEnded."""

    def end_user(self, user: str, until: datetime) -> int:
        """Forget this person's tokens and refuse those of sign-ins that began up to `until`.

        Both in one step, so no token slips in between. Returns how many still worked.
        """

    def find(self, token_id: str) -> Entry | None:
        """Return the entry, or None when it is unknown, removed or expired."""

    def remove(self, token_id: str) -> bool:
        """Forget a token. True for one caller only, however many ask at once."""

    def count(self) -> int:
        """How many tokens are being remembered."""


class TicketStore(Protocol):
    """The sign-in tickets that nobody has used yet."""

    def add(self, ticket: str, entry: Entry) -> None:
        """Keep a ticket, or raise AccessEnded."""

    def end_user(self, user: str, until: datetime) -> int:
        """As for tokens."""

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
        # Until when each person's sign-ins are refused. Only an administrator adds one.
        self._ended: dict[str, datetime] = {}
        self._lock = Lock()

    def add(self, key: str, entry: Entry) -> None:
        now = self._now()
        with self._lock:
            ended = self._ended.get(entry.user)
            if ended is not None and (entry.since is None or entry.since <= ended):
                raise AccessEnded("Access was ended")
            # Forget expired entries here, so the list cannot grow without end.
            self._entries = {name: item for name, item in self._entries.items() if item.expires > now}
            self._entries[key] = entry

    def end_user(self, user: str, until: datetime) -> int:
        now = self._now()
        with self._lock:
            # Never earlier than before, or a second order could let an old sign-in through.
            self._ended[user] = max(until, self._ended.get(user, until))
            theirs = [key for key, item in self._entries.items() if item.user == user]
            return sum(self._entries.pop(key).expires > now for key in theirs)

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
