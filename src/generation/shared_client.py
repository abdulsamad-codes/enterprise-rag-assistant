"""One model client for the whole service, made once and closed at the end."""

from collections.abc import Callable
from threading import Lock

from src.generation.answer import LLMClient


class SharedClient:
    """Makes one client on first use and gives the same one to every caller.

    It works with any LLMClient. That protocol promises only generate(), so prepare() and
    close() are called on a client that has them and skipped on one that does not.
    """

    def __init__(self, factory: Callable[[], LLMClient]) -> None:
        self._factory = factory
        self._client: LLMClient | None = None
        self._lock = Lock()

    def get(self) -> LLMClient:
        """Return the client. A factory that fails is tried again on the next call."""
        # Held while the client is made, so questions that arrive together make only one.
        with self._lock:
            if self._client is None:
                self._client = self._factory()
            return self._client

    def prepare(self) -> None:
        """Do the slow work of a first call now. An error may come from a library, so its
        text must not be shown."""
        prepare = getattr(self.get(), "prepare", None)
        if prepare is not None:
            prepare()

    def close(self) -> None:
        """Close the client, if one was made. A later get() makes a new one. Never raises."""
        with self._lock:
            client, self._client = self._client, None
        # Outside the lock, because closing may take a while.
        close = getattr(client, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                # The service is ending, so there is nothing left to protect. Not logged
                # either: a library's message may quote the key.
                pass
