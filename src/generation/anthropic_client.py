"""Anthropic (Claude) behind the shared provider client."""

from src.generation.answer import Completion
from src.generation.citations import REPLY_SCHEMA
from src.generation.provider import MAX_REPLY_TOKENS, no_debug_logs
from src.generation.provider_client import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT,
    ProviderClient,
    only_as_checked,
)

ADDRESS = "https://api.anthropic.com"


def _default_factory(**kwargs):
    from anthropic import AsyncAnthropic

    # After the import, because the library reads its own log setting while it is loaded.
    no_debug_logs("anthropic")
    no_debug_logs("httpx2")

    # Tracing is off, because it could copy questions and documents into another system.
    return only_as_checked(AsyncAnthropic(open_telemetry=False, **kwargs))


class AnthropicClient(ProviderClient):
    KEY_SETTING = "ANTHROPIC_API_KEY"
    ADDRESS = ADDRESS

    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        client_factory=_default_factory,
        base_url: str = ADDRESS,
    ) -> None:
        super().__init__(model, api_key, timeout, max_retries, client_factory, base_url)

    def _endpoint(self):
        return self._sdk.messages

    def _fields(self, prompt: str) -> dict:
        return {
            "model": self.model,
            "max_tokens": MAX_REPLY_TOKENS,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {
                # Thinking uses up the time and the tokens of the reply.
                "effort": "low",
                "format": {"type": "json_schema", "schema": REPLY_SCHEMA},
            },
        }

    def _read(self, reply) -> Completion:
        texts = [part.text for part in reply.content if part.type == "text"]
        usage = getattr(reply, "usage", None)
        return Completion(
            text=texts[-1] if texts else "",
            finished=reply.stop_reason == "end_turn",
            prompt_tokens=getattr(usage, "input_tokens", None),
            completion_tokens=getattr(usage, "output_tokens", None),
        )
