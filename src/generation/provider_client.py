"""What every provider's client does the same way: one time limit, safe errors and closing.

A client for one provider is a small subclass. It says how a request is written and how a
reply is read; everything that protects the key, the documents and the caller is here.
"""

import asyncio
import inspect
import os
import platform
import socket
import threading
import time
import weakref

from src.generation.answer import Completion
from src.generation.provider import ProviderError, ProviderTimeout, checked_address

# Seconds. The longest a caller ever waits for one generate() call (NFR-01), with every
# retry, wait and slow response included. Nothing passed to the constructor extends it.
LATENCY_BUDGET = 8.0

# Seconds. The wait ends this much before the budget, because waking the waiting thread
# on a busy machine takes time too.
_WAKE_MARGIN = 0.25

# Seconds. The longest close() waits, so a connection that does not close cannot hold up
# the end of the program.
CLOSE_BUDGET = 2.0

# Retries, not attempts: the SDK makes max_retries + 1 requests. The libraries default
# this to 2, which is three attempts.
DEFAULT_MAX_RETRIES = 1

# Seconds, for each network read or write. It is not a limit on an attempt: a reply that
# arrives in small pieces restarts it every time. The SDK also waits between attempts,
# for up to 60 seconds if the provider asks. LATENCY_BUDGET is what limits the whole call.
# The same length, because the provider sends nothing until the whole answer is written: a
# shorter limit would cut off an answer that still fits, and pay for it twice. A retry is
# therefore only for calls that fail quickly.
DEFAULT_TIMEOUT = LATENCY_BUDGET


# Provider calls run on one event loop in one background thread, shared by every client.
# A thread that is waiting on a socket or sleeping cannot be stopped from outside, so a
# thread for each call would leave abandoned ones behind. A task on a loop can be
# cancelled wherever it waits, which closes its connection and prevents its next retry.
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_loop_lock = threading.Lock()

# The one step that cannot be cancelled is the operating system's name lookup, so it gets
# a thread of its own. This limits how many can be stuck at once.
_lookup_slots = threading.BoundedSemaphore(32)


async def _lookup(host, port, *, family=0, type=0, proto=0, flags=0):
    """Replace loop.getaddrinfo, whose threads would hold up shutdown while stuck."""
    loop, slots = asyncio.get_running_loop(), _lookup_slots
    result = loop.create_future()

    def deliver(addresses, error):
        # The call may have been abandoned while the lookup was running.
        if result.done():
            return
        if error is not None:
            result.set_exception(error)
        else:
            result.set_result(addresses)

    def work():
        addresses, error = None, None
        try:
            addresses = socket.getaddrinfo(host, port, family, type, proto, flags)
        except Exception as problem:
            error = problem
        finally:
            slots.release()
        loop.call_soon_threadsafe(deliver, addresses, error)

    if not slots.acquire(blocking=False):
        raise OSError("too many name lookups are already waiting")
    try:
        # A daemon thread, so Python can exit without waiting for it.
        threading.Thread(target=work, name="provider-lookup", daemon=True).start()
    except BaseException:
        slots.release()
        raise
    return await result


def _provider_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread
    with _loop_lock:
        # Also false after a fork, where the child process does not inherit the thread.
        if _loop_thread is None or not _loop_thread.is_alive():
            _loop = asyncio.new_event_loop()
            _loop.getaddrinfo = _lookup
            _loop_thread = threading.Thread(
                target=_loop.run_forever, name="provider-calls", daemon=True
            )
            _loop_thread.start()
        return _loop


def _close_sdk(sdk):
    """Start closing the connections of a client that nobody uses any more.

    Returns the running task, or None when there is nothing to close.
    """
    # No lock here: Python may run this at any moment, even while this thread holds it.
    # Without a loop no call was ever made, so there is nothing to close.
    if _loop is not None and hasattr(sdk, "close"):
        return asyncio.run_coroutine_threadsafe(sdk.close(), _loop)
    return None


def only_as_checked(sdk):
    """Make a library send requests only to the address we checked, with only our headers.

    Every client factory calls this. checked_address() looks at the address once, so nothing
    may change it later.
    """
    changes = [
        # On by default. A redirect would send the question and the documents to an address
        # that nobody checked. Now the redirect itself is the answer, which is an error.
        (sdk._client, "follow_redirects", False),
        # Filled from the library's own setting, such as OPENAI_CUSTOM_HEADERS. It can replace
        # the key and the host name.
        (sdk, "_custom_headers", {}),
    ]
    if sdk.base_url.scheme == "http":
        # Only this machine may be reached without encryption (checked_address). A proxy named
        # in HTTP_PROXY would receive the question and the documents in readable form.
        changes.append((sdk._client, "_mounts", {}))
    for owner, name, value in changes:
        # Read first: if a new version of a library names this differently, the start fails
        # here instead of going on without the protection.
        getattr(owner, name)
        setattr(owner, name, value)
    return sdk


class ProviderClient:
    """One provider behind the narrow `LLMClient` shape that generation depends on.

    `client_factory` is the seam the tests use: it is given a fake, so nothing here
    needs an API key or a network connection to be exercised. Its requests run on the
    shared loop, so one that does real work must be async; a plain function is accepted
    for fakes that return at once.

    One client can be used by many threads at the same time.
    """

    # Set by each subclass. The address is always given to the library: without it, the
    # library takes one from its own setting, and the key and documents could go elsewhere.
    KEY_SETTING: str
    ADDRESS: str

    def __init__(self, model, api_key, timeout, max_retries, client_factory, base_url) -> None:
        # An explicit key wins, so a caller can pass one without touching the process
        # environment. Otherwise the environment is the only source: .env is never read.
        # Stripped, because a key read from a file often ends with a line break.
        key = (api_key or os.environ.get(self.KEY_SETTING) or "").strip()
        if not key:
            # Refused here, before any client exists, so a missing key surfaces as a
            # configuration fault instead of a question the documents cannot answer.
            raise ValueError(
                f"{self.KEY_SETTING} is not set. Export it in the environment before asking."
            )

        checked_address(base_url)

        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        # The key is handed to the SDK and never kept on this object, so it cannot be
        # printed by an ordinary repr or dumped into a log line (rule 9).
        # max_retries is passed explicitly every time. Omitting it restores the SDK's
        # own default of 2, which is three attempts.
        self._sdk = client_factory(
            api_key=key, base_url=base_url, timeout=timeout, max_retries=max_retries
        )
        # An async client does not close its sockets when it is dropped. A caller that never
        # calls close() would leave a connection open for each client it made.
        weakref.finalize(self, _close_sdk, self._sdk).atexit = False

    def _endpoint(self):
        """The part of the library that takes a request."""
        raise NotImplementedError

    def _fields(self, prompt: str) -> dict:
        """The request, in this provider's words."""
        raise NotImplementedError

    def _read(self, reply) -> Completion:
        """The reply, in our words. An AttributeError or TypeError means an unknown form."""
        raise NotImplementedError

    def prepare(self) -> None:
        """Do the slow work of a first call now, without contacting the provider."""
        # The SDK sends the system's version with each request. Asking Windows for it is
        # slow, and Python remembers the answer for the whole program.
        platform.platform()
        # The SDK loads this part of itself on first use.
        self._endpoint()

    def close(self) -> None:
        """Close the connections, waiting at most CLOSE_BUDGET. The SDK refuses later calls."""
        closing = _close_sdk(self._sdk)
        if closing is None:
            return
        try:
            closing.result(timeout=CLOSE_BUDGET)
        except Exception:
            # Too slow or failed. The caller cannot do anything about it, and the SDK's own
            # error may quote the key.
            closing.cancel()

    @property
    def worst_case_seconds(self) -> float:
        """Timeout across attempts, never more than the budget.

        Read off the instance rather than the module constants, because an override is
        allowed. This is an estimate for ordinary failures: waits between attempts and
        slow replies come on top, and only LATENCY_BUDGET limits those.
        """
        # retries + 1, because max_retries counts the repeats, not the attempts.
        return min(self.timeout * (self.max_retries + 1), LATENCY_BUDGET)

    async def _request(self, prompt: str):
        reply = self._endpoint().create(**self._fields(prompt))
        return await reply if inspect.isawaitable(reply) else reply

    def _complete(self, prompt: str):
        """Run one request and wait for it, but never past the budget."""
        stop_at = time.monotonic() + LATENCY_BUDGET - _WAKE_MARGIN
        call = asyncio.run_coroutine_threadsafe(self._request(prompt), _provider_loop())
        try:
            return call.result(timeout=max(0.0, stop_at - time.monotonic()))
        except TimeoutError:
            failure = ProviderTimeout(f"no reply within {LATENCY_BUDGET:g} seconds")
        except Exception as error:
            # Only the kind of error is kept. The provider's text can quote the key, and
            # the SDK's error object holds the request, whose headers contain it.
            status = getattr(error, "status_code", None)
            if not isinstance(status, int):
                status = None
            detail = f" (HTTP {status})" if status else ""
            failure = ProviderError(f"{type(error).__name__}{detail}", status)
        finally:
            # Stops an abandoned call on the loop. A finished one is not affected.
            call.cancel()
        # Raised here, outside the except block, so Python does not attach the original.
        raise failure

    def generate(self, prompt: str) -> Completion:
        """Send one prompt and return the model's reply with what it cost.

        Raises UnfinishedReply for a reply that was cut off, filtered or empty.
        """
        reply = self._complete(prompt)
        try:
            return self._read(reply)
        except (AttributeError, TypeError):
            # The SDK hands over a reply that is not JSON as plain text.
            pass
        raise ProviderError("the reply has an unknown form")
