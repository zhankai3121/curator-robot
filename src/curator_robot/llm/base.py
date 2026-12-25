"""Abstract LLM provider contract."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class LLMProvider(ABC):
    """Provider-agnostic interface for structured generation."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Identifier of the backing provider (gemini, anthropic, openai)."""

    @abstractmethod
    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        max_output_tokens: int = 4096,
    ) -> T:
        """Generate a response validated strictly against the provided Pydantic schema."""
