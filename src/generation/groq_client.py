"""Groq behind the shared provider client."""

from src.generation.answer import Completion
from src.generation.provider import MAX_REPLY_TOKENS, no_debug_logs
from src.generation.provider_client import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT,
    ProviderClient,
    only_as_checked,
)

# The design names Groq and does not fix a model. This is the strongest one that the
# project's key can reach, checked with the provider's own model list.
DEFAULT_MODEL = "openai/gpt-oss-120b"
GROQ_ADDRESS = "https://api.groq.com"


def _default_factory(**kwargs):
    # Imported here, so this module can be read without the package.
    from groq import AsyncGroq

    # After the import, because the SDK reads GROQ_LOG while it is loaded.
    no_debug_logs("groq")

    return only_as_checked(AsyncGroq(**kwargs))


class GroqClient(ProviderClient):
    KEY_SETTING = "GROQ_API_KEY"
    ADDRESS = GROQ_ADDRESS

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        api_key: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        client_factory=_default_factory,
        base_url: str = GROQ_ADDRESS,
    ) -> None:
        super().__init__(model, api_key, timeout, max_retries, client_factory, base_url)

    def _endpoint(self):
        return self._sdk.chat.completions

    def _fields(self, prompt: str) -> dict:
        return {
            "model": self.model,
            # One user message: the prompt already carries its own framing.
            "messages": [{"role": "user", "content": prompt}],
            # No sampling, so the evaluation measures the system and not the randomness.
            "temperature": 0,
            "max_completion_tokens": MAX_REPLY_TOKENS,
        }

    def _read(self, reply) -> Completion:
        choice = reply.choices[0] if reply.choices else None
        usage = getattr(reply, "usage", None)
        return Completion(
            text=(choice.message.content or "") if choice else "",
            # "stop" is the only reason that means the model came to its end.
            finished=choice is not None and choice.finish_reason == "stop",
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
        )
