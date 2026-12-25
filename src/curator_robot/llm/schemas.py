"""Pydantic schemas enforcing structured LLM outputs."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class ReferenceLink(BaseModel):
    """Authoritative source cited in a learning note."""

    title: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=8, max_length=600)

    @field_validator("url")
    @classmethod
    def _validate_http_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
            raise ValueError("Reference URL must start with http:// or https://")
        return cleaned


class DraftGenerationOutput(BaseModel):
    """Structured payload returned by the LLM for a single security learning draft."""

    cheat_sheet: list[str] = Field(
        min_length=3,
        max_length=3,
        description="3 concise technical takeaways for the human reviewer to learn from.",
    )
    references: list[ReferenceLink] = Field(
        min_length=1,
        max_length=6,
        description="Authoritative source URLs grounded in fetched context.",
    )
    hook_options: list[str] = Field(
        min_length=3,
        max_length=3,
        description="3 distinct opening hooks (target <= 20 Traditional Chinese characters each).",
    )
    segments: list[str] = Field(
        min_length=1,
        max_length=5,
        description="Body segments (1 for SINGLE, 3-5 for THREAD), excluding the chosen hook.",
    )
    memory_summary: str = Field(
        min_length=5,
        max_length=160,
        description="Short summary persisted to long-term memory for future continuity.",
    )
    has_open_question: bool = Field(
        default=False,
        description="Whether the closing invites open-ended practical discussion.",
    )

    @field_validator("cheat_sheet", "hook_options", "segments")
    @classmethod
    def _strip_non_empty(cls, items: list[str]) -> list[str]:
        cleaned = [item.strip() for item in items if item and item.strip()]
        if len(cleaned) != len(items):
            raise ValueError("List items must not be empty")
        return cleaned


class TechnicalFactCheckOutput(BaseModel):
    """Structured verdict returned by the independent Stage-2 technical fact-checker."""

    passed: bool = Field(
        description=(
            "True ONLY when there are zero factual errors, zero fabricated claims/numbers/versions, "
            "zero broken technical causality, and zero role/direction inversions."
        ),
    )
    factual_errors: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="Concrete technical or factual errors detected (empty list if passed=True).",
    )
    unsupported_claims: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="Fabricated or unverified versions, stats, CVE details, or fake stories.",
    )
    correction_instructions: str = Field(
        default="",
        max_length=1200,
        description="Surgical instructions to fix every detected factual issue without inventing new claims.",
    )


class SafetyVerdict(BaseModel):
    """Structured JSON verdict returned by the Layer 1 safety/sentiment classifier."""

    action: Literal["REPLY", "IGNORE", "CIRCUIT_BREAK"]
    reason: str = Field(min_length=1, max_length=300)
    sentiment: Literal["POSITIVE", "NEUTRAL", "NEGATIVE", "HOSTILE", "DISTRESS"]
    prompt_injection_detected: bool = False
    crisis_detected: bool = False
    sensitive_topic_detected: bool = False
