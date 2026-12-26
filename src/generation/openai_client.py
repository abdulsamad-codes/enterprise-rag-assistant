"""OpenAI, or a server that offers its Responses API, behind the shared provider client."""

from src.generation.answer import Completion
from src.generation.citations import REPLY_SCHEMA
from src.generation.provider import MAX_REPLY_TOKENS, no_debug_logs
from src.generation.provider_client import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT,
    ProviderClient,
    only_as_checked,
)

ADDRESS = "https://api.openai.com/v1"


def _default_factory(**kwargs):
    from openai import AsyncOpenAI

    # After the import, because the library reads its own log setting while it is loaded.
    no_debug_logs("openai")
    no_debug_logs("httpx2")

    return only_as_checked(AsyncOpenAI(**kwargs))


class OpenAIClient(ProviderClient):
    KEY_SETTING = "OPENAI_API_KEY"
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
        return self._sdk.responses

    def _fields(self, prompt: str) -> dict:
        return {
            "model": self.model,
            "input": prompt,
            "max_output_tokens": MAX_REPLY_TOKENS,
            # Otherwise OpenAI keeps the question and the documents for at least 30 days.
            "store": False,
            "reasoning": {"effort": "low"},
            "text": {
                "format": {
                    "type": "json_schema", "name": "reply", "strict": True,
                    "schema": REPLY_SCHEMA,
                }
            },
        }

    def _read(self, reply) -> Completion:
        parts = [part for item in reply.output if item.type == "message" for part in item.content]
        usage = getattr(reply, "usage", None)
        return Completion(
            text="".join(part.text for part in parts if part.type == "output_text"),
            finished=reply.status == "completed" and all(p.type != "refusal" for p in parts),
            prompt_tokens=getattr(usage, "input_tokens", None),
            completion_tokens=getattr(usage, "output_tokens", None),
        )
