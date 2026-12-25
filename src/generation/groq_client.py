import asyncio
import inspect
import os
import platform
import socket
import threading
import time
import weakref

from src.generation.answer import Completion
from src.generation.provider import (
    MAX_REPLY_TOKENS,
    ProviderError,
    ProviderTimeout,
    checked_address,
    no_debug_logs,
)

# Kept here so the model is changed in one place. The design names Groq behind an
# LLMClient interface and does not fix a model; AGENTS.md section 3 planned Llama 3.3
# 70B, but Groq serves no Llama model to this project's key, so the default is the
# strongest model the key can reach. Verified with the provider's own model list.
DEFAULT_MODEL = "openai/gpt-oss-120b"

# Always given to the SDK. Without it the SDK takes GROQ_BASE_URL from the environment, and
# one wrong setting would send the key and the documents to another server.
GROQ_ADDRESS = "https://api.groq.com"

# Seconds. The longest a caller ever waits for one generate() call (NFR-01), with every
# retry, wait and slow response included. Nothing passed to the constructor extends it.
LATENCY_BUDGET = 8.0

# Seconds. The wait ends this much before the budget, because waking the waiting thread
# on a busy machine takes time too.
_WAKE_MARGIN = 0.25

# Seconds. The longest close() waits, so a connection that does not close cannot hold up
# the end of the program.
CLOSE_BUDGET = 2.0

# Retries, not attempts: the SDK makes max_retries + 1 requests. groq.Groq defaults
# this to 2, which is three attempts, and we never set it.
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


def _default_factory(**kwargs):
    """Build the real SDK client.

    Imported inside the function so the module can be read, and its tests run, without
    the groq package being installed.
    """
    from groq import AsyncGroq

    # After the import, because the SDK reads GROQ_LOG while it is loaded.
    no_debug_logs("groq")

    return AsyncGroq(**kwargs)


class GroqClient:
    """Groq behind the narrow `LLMClient` shape that generation depends on.

    `client_factory` is the seam the tests use: it is given a fake, so nothing here
    needs an API key or a network connection to be exercised. Its `create` runs on the
    shared loop, so one that does real work must be async; a plain function is accepted
    for fakes that return at once.

    One client can be used by many threads at the same time.
    """

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        api_key: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        client_factory=_default_factory,
        base_url: str = GROQ_ADDRESS,
    ) -> None:
        # An explicit key wins, so a caller can pass one without touching the process
        # environment. Otherwise the environment is the only source: .env is never read.
        # Stripped, because a key read from a file often ends with a line break.
        key = (api_key or os.environ.get("GROQ_API_KEY") or "").strip()
        if not key:
            # Refused here, before any client exists, so a missing key surfaces as a
            # configuration fault instead of a question the documents cannot answer.
            raise ValueError(
                "GROQ_API_KEY is not set. Export it in the environment before asking."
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

    def prepare(self) -> None:
        """Do the slow work of a first call now, without contacting the provider."""
        # The SDK sends the system's version with each request. Asking Windows for it is
        # slow, and Python remembers the answer for the whole program.
        platform.platform()
        # The SDK loads this part of itself on first use.
        self._sdk.chat.completions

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
        reply = self._sdk.chat.completions.create(
            model=self.model,
            # One user message: the prompt already carries its own framing, and a
            # second system message would be another place for instructions to drift.
            messages=[{"role": "user", "content": prompt}],
            # No sampling, so the same prompt gives the same answer across runs and
            # evaluation measures the system rather than the randomness.
            temperature=0,
            max_completion_tokens=MAX_REPLY_TOKENS,
        )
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
        completion = self._complete(prompt)

        # The SDK hands over a reply that is not JSON as plain text.
        if not hasattr(completion, "choices"):
            raise ProviderError("the reply has an unknown form")
        choice = completion.choices[0] if completion.choices else None

        # Read with getattr: a provider that reports no usage at all is a missing
        # attribute, not an error, and the reply is still a perfectly good reply.
        usage = getattr(completion, "usage", None)

        return Completion(
            # The SDK types content as optional. Completion refuses an empty text.
            text=(choice.message.content or "") if choice else "",
            # "stop" is the only reason that means the model came to its end. Any other,
            # also one that Groq adds later, means the text may be incomplete.
            finished=choice is not None and choice.finish_reason == "stop",
            # getattr again per field, because a provider may report one and not the
            # other. A field that is absent stays None; it is never defaulted to 0,
            # which would claim a measurement nobody made (NFR-04).
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
        )
