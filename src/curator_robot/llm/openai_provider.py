"""OpenAI LLM provider adapter (optional dependency)."""

from __future__ import annotations

from typing import TypeVar

from pydantic import BaseModel

from curator_robot.llm.base import LLMProvider

T = TypeVar("T", bound=BaseModel)


class OpenAIProvider(LLMProvider):
    """OpenAI provider using Structured Outputs."""

    def __init__(self, api_key: str, model: str = "gpt-4.1-mini") -> None:
        if not api_key:
            raise ValueError("OPENAI_API_KEY must be configured before invoking OpenAIProvider.")
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise ImportError("OpenAI SDK not installed. Run: pip install -e '.[openai]'") from exc
        self._model = model
        self._client = AsyncOpenAI(api_key=api_key)

    @property
    def provider_name(self) -> str:
        return "openai"

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        max_output_tokens: int = 4096,
    ) -> T:
        completion = await self._client.beta.chat.completions.parse(
            model=self._model,
            max_completion_tokens=max_output_tokens,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            response_format=schema,
        )
        parsed = completion.choices[0].message.parsed
        if parsed is None:
            raise RuntimeError("OpenAI did not return a parsed structured response.")
        return parsed
