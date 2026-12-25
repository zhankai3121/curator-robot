"""Google Gemini LLM provider via official google-genai SDK with transient retry."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel

from curator_robot.llm.base import LLMProvider

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

RETRYABLE_HTTP_CODES = {500, 502, 503, 504}


class GeminiProvider(LLMProvider):
    """Gemini provider using structured JSON output validated by Pydantic."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.8-flash",
        *,
        max_retries: int = 3,
        retry_delays_seconds: tuple[float, ...] = (8.0, 20.0, 40.0),
    ) -> None:
        if not api_key or api_key == "YOUR_GEMINI_API_KEY":
            raise ValueError("GEMINI_API_KEY must be configured before invoking GeminiProvider.")
        self._model = model
        self._max_retries = max_retries
        self._retry_delays = retry_delays_seconds
        # Disable hidden 5x SDK internal retries so transient 503/429 never silently burns daily Free Tier RPD
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=1)
            ),
        )

    @property
    def provider_name(self) -> str:
        return "gemini"

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        max_output_tokens: int = 4096,
    ) -> T:
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            response_schema=schema,
            max_output_tokens=max_output_tokens,
            temperature=0.7,
        )

        last_exc: Exception | None = None
        for attempt in range(1, self._max_retries + 2):
            try:
                response = await self._client.aio.models.generate_content(
                    model=self._model,
                    contents=user_prompt,
                    config=config,
                )
                parsed = getattr(response, "parsed", None)
                if isinstance(parsed, schema):
                    return parsed
                text = getattr(response, "text", None)
                if not text:
                    raise RuntimeError("Gemini returned an empty response body.")
                return schema.model_validate_json(text)
            except genai_errors.APIError as exc:
                last_exc = exc
                status_code = getattr(exc, "code", None)
                err_text = str(exc)
                is_daily_quota = status_code == 429 and (
                    "PerDay" in err_text or "per day" in err_text.lower()
                )
                if status_code in RETRYABLE_HTTP_CODES and not is_daily_quota and attempt <= self._max_retries:
                    base_delay = (
                        self._retry_delays[attempt - 1]
                        if attempt - 1 < len(self._retry_delays)
                        else self._retry_delays[-1]
                    )
                    delay = base_delay + random.uniform(0.5, 3.0)
                    logger.warning(
                        "Gemini transient API error (code=%s, attempt %d/%d); retrying in %.1fs...",
                        status_code,
                        attempt,
                        self._max_retries,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

        raise last_exc or RuntimeError("Gemini generation failed after retries.")
