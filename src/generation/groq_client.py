import os

from src.generation.answer import Completion

# Kept here so the model is changed in one place. The design names Groq behind an
# LLMClient interface and does not fix a model; AGENTS.md section 3 planned Llama 3.3
# 70B, but Groq serves no Llama model to this project's key, so the default is the
# strongest model the key can reach. Verified with the provider's own model list.
DEFAULT_MODEL = "openai/gpt-oss-120b"

# Seconds. The whole-query p95 target from NFR-01. Every attempt this client makes
# has to fit inside it, so it is the number the timeout and the retry cap are chosen
# against rather than a figure either one is compared to on its own.
LATENCY_BUDGET = 8.0

# Retries, not attempts: the SDK makes max_retries + 1 requests. groq.Groq defaults
# this to 2, which is three attempts, and we never set it.
DEFAULT_MAX_RETRIES = 1

# Seconds, per attempt. Chosen so that DEFAULT_MAX_RETRIES + 1 attempts fit inside
# LATENCY_BUDGET. It spends the whole budget on the model call and leaves nothing for
# retrieval, which is a guess, not a measurement: roadmap item 16 replaces it with a
# measured figure. A guess visibly at the limit is preferable to one that looks
# comfortable and is not.
DEFAULT_TIMEOUT = 4.0


def _default_factory(**kwargs):
    """Build the real SDK client.

    Imported inside the function so the module can be read, and its tests run, without
    the groq package being installed.
    """
    from groq import Groq

    return Groq(**kwargs)


class GroqClient:
    """Groq behind the narrow `LLMClient` shape that generation depends on.

    `client_factory` is the seam the tests use: it is given a fake, so nothing here
    needs an API key or a network connection to be exercised.
    """

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        api_key: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        client_factory=_default_factory,
    ) -> None:
        # An explicit key wins, so a caller can pass one without touching the process
        # environment. Otherwise the environment is the only source: .env is never read.
        key = api_key or os.environ.get("GROQ_API_KEY")
        if not key:
            # Refused here, before any client exists, so a missing key surfaces as a
            # configuration fault instead of a question the documents cannot answer.
            raise ValueError(
                "GROQ_API_KEY is not set. Export it in the environment before asking."
            )

        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        # The key is handed to the SDK and never kept on this object, so it cannot be
        # printed by an ordinary repr or dumped into a log line (rule 9).
        # max_retries is passed explicitly every time. Omitting it restores the SDK's
        # own default of 2, which is three attempts, and no timeout short enough to fit
        # the budget would survive being multiplied by three.
        self._sdk = client_factory(api_key=key, timeout=timeout, max_retries=max_retries)

    @property
    def worst_case_seconds(self) -> float:
        """How long one call may take, retries included.

        Read off the instance rather than the module constants, because an override is
        allowed: the evaluation runner (roadmap item 26) makes many calls where
        completeness matters and latency does not, and refusing one would only be worked
        around with a subclass, putting the budget in two places. What this client must
        not do is misreport the cost, so a caller who shortens the timeout while leaving
        the retries alone can see what the combination actually comes to.
        """
        # retries + 1, because max_retries counts the repeats, not the attempts.
        return self.timeout * (self.max_retries + 1)

    def generate(self, prompt: str) -> Completion:
        """Send one prompt and return the model's reply with what it cost."""
        completion = self._sdk.chat.completions.create(
            model=self.model,
            # One user message: the prompt already carries its own framing, and a
            # second system message would be another place for instructions to drift.
            messages=[{"role": "user", "content": prompt}],
            # No sampling, so the same prompt gives the same answer across runs and
            # evaluation measures the system rather than the randomness.
            temperature=0,
        )

        content = completion.choices[0].message.content

        # Read with getattr: a provider that reports no usage at all is a missing
        # attribute, not an error, and the reply is still a perfectly good reply.
        usage = getattr(completion, "usage", None)

        return Completion(
            # The SDK types content as optional. An empty string travels on to the
            # citation check, which refuses what it cannot parse, rather than raising.
            text=content or "",
            # getattr again per field, because a provider may report one and not the
            # other. A field that is absent stays None; it is never defaulted to 0,
            # which would claim a measurement nobody made (NFR-04).
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
        )
