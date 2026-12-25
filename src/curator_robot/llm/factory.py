"""Factory to instantiate the configured LLMProvider."""

from __future__ import annotations

from curator_robot.config import Settings
from curator_robot.llm.anthropic_provider import AnthropicProvider
from curator_robot.llm.base import LLMProvider
from curator_robot.llm.gemini_provider import GeminiProvider
from curator_robot.llm.openai_provider import OpenAIProvider


def create_llm_provider(settings: Settings) -> LLMProvider:
    """Create the configured LLM provider from Settings."""
    provider = settings.llm_provider
    if provider == "gemini":
        return GeminiProvider(api_key=settings.gemini_api_key, model=settings.llm_model)
    if provider == "anthropic":
        return AnthropicProvider(api_key=settings.anthropic_api_key, model=settings.llm_model)
    if provider == "openai":
        return OpenAIProvider(api_key=settings.openai_api_key, model=settings.llm_model)
    raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")
