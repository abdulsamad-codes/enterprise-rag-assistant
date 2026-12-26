"""Chooses the model provider from the settings (FR-23)."""

import os

from src.generation.answer import LLMClient
from src.generation.groq_client import DEFAULT_MODEL
from src.generation.provider import checked_address

PROVIDERS = ("groq", "anthropic", "openai")


def model_client() -> LLMClient:
    """Make the client that the settings ask for. A wrong setting raises ValueError."""
    provider = os.environ.get("MODEL_PROVIDER") or "groq"
    if provider not in PROVIDERS:
        raise ValueError("MODEL_PROVIDER must be groq, anthropic or openai")

    model = os.environ.get("MODEL_NAME", "").strip()
    if not model and provider == "groq":
        model = DEFAULT_MODEL
    if not model:
        raise ValueError("MODEL_NAME is not set. It is needed unless MODEL_PROVIDER is groq")

    settings = {"model": model}
    address = os.environ.get("MODEL_ADDRESS", "").strip()
    if address:
        try:
            settings["base_url"] = checked_address(address)
        except ValueError as error:
            problem = f"MODEL_ADDRESS is wrong. {error}"
        else:
            problem = None
        if problem:
            raise ValueError(problem)

    if provider == "anthropic":
        from src.generation.anthropic_client import AnthropicClient as Client
    elif provider == "openai":
        from src.generation.openai_client import OpenAIClient as Client
    else:
        from src.generation.groq_client import GroqClient as Client
    try:
        return Client(**settings)
    except ImportError:
        pass
    packages = "requirements.txt" if provider == "groq" else "requirements-providers.txt"
    raise ValueError(
        f"The package for MODEL_PROVIDER={provider} is not installed. Install {packages}"
    )
