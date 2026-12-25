"""Anthropic Claude LLM provider adapter (optional dependency)."""

from __future__ import annotations

import json
from typing import TypeVar

from pydantic import BaseModel

from curator_robot.llm.base import LLMProvider

T = TypeVar("T", bound=BaseModel)


class AnthropicProvider(LLMProvider):
    """Claude provider using tool-use / JSON schema extraction."""

    def __init__(self, api_key: str, model: str = "claude-sonnet-4-5") -> None:
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY must be configured before invoking AnthropicProvider.")
        try:
            from anthropic import AsyncAnthropic
        except ImportError as exc:
            raise ImportError(
                "Anthropic SDK not installed. Run: pip install -e '.[anthropic]'"
            ) from exc
        self._model = model
        self._client = AsyncAnthropic(api_key=api_key)

    @property
    def provider_name(self) -> str:
        return "anthropic"

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        max_output_tokens: int = 4096,
    ) -> T:
        schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        strict_user_prompt = (
            f"{user_prompt}\n\n"
            f"Respond ONLY with valid JSON conforming to this schema:\n{schema_json}"
        )
        message = await self._client.messages.create(
            model=self._model,
            max_tokens=max_output_tokens,
            system=system_prompt,
            messages=[{"role": "user", "content": strict_user_prompt}],
        )
        raw_text = "".join(
            block.text for block in message.content if getattr(block, "type", "") == "text"
        ).strip()
        if raw_text.startswith("```"):
            raw_text = raw_text.strip("`").removeprefix("json").strip()
        return schema.model_validate_json(raw_text)
