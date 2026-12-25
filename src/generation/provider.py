"""Rules that hold for every model provider, whichever one is used."""

import logging
from urllib.parse import urlsplit

# The longest reply to ask any provider for, in tokens. At the 500 tokens a second that Groq
# publishes for the model, it takes 6 of the 8 seconds a call may last. A model that thinks
# first uses part of it for that. A reply that reaches the limit is an UnfinishedReply.
MAX_REPLY_TOKENS = 3_000

_THIS_MACHINE = {"localhost", "127.0.0.1", "::1"}


class ProviderError(RuntimeError):
    """The provider call failed. The message is ours and never quotes the provider's.

    status_code is the HTTP status, or None when no response arrived. It lets a caller
    tell a rate limit (429) from a wrong key (401) without reading the message.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ProviderTimeout(ProviderError):
    """The provider call was stopped because it reached its time limit."""


class UnfinishedReply(ProviderError):
    """The provider replied, but the text was cut off, filtered or empty.

    It says nothing about the documents, so it is never "not found". It was paid for, so
    it carries its token counts; None means that the provider did not report one.
    """

    def __init__(self, prompt_tokens: int | None, completion_tokens: int | None) -> None:
        super().__init__("the reply did not finish")
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens


def checked_address(address: str) -> str:
    """Return the address, or raise ValueError if the key and documents must not go there."""
    try:
        parts = urlsplit(address)
        host, _port = parts.hostname, parts.port  # Reading a wrong port raises ValueError.
    except ValueError:
        host = None
    # An "@" means a name or password in the address, which would end up in logs.
    if host and "@" not in address:
        if parts.scheme == "https" or (parts.scheme == "http" and host in _THIS_MACHINE):
            return address
    # The address is not repeated, because it may hold a password.
    raise ValueError(
        "The address of the model provider must start with https:// and contain no password. "
        "http:// is accepted only for this machine."
    )


def no_debug_logs(library: str) -> None:
    """Keep a provider library's debug messages out of every log: they hold the whole prompt.

    Call it after the library is imported, because some read their own setting then.
    """
    logger = logging.getLogger(library)
    # Unset counts as below INFO: the library would follow the level of the whole program.
    if logger.level < logging.INFO:
        logger.setLevel(logging.INFO)
