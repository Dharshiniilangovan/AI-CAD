from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from app.models.enums import ModelTier

T = TypeVar("T")


class LLMError(Exception):
    """The LLM call failed (network, HTTP error, or no valid structured reply)."""

    # Replies the model gave in this call before it failed (set by the client).
    completed_attempts: int = 0


class LLMUnreachable(LLMError):
    """Ollama could not be connected to at all (refused, or no connection within the connect
    timeout): it is down. An HTTP error or a read timeout is an LLMError, not this."""


class LLMOutputError(LLMError):
    """The model answered, but no reply passed the schema and the caller's checks."""


@dataclass
class LLMResult:
    content: str
    thinking: str | None
    model: str
    tier: ModelTier
    prompt_tokens: int | None
    completion_tokens: int | None
    total_duration_ms: float
    attempts: int
    raw: dict[str, Any] = field(repr=False, default_factory=dict)


@dataclass
class StructuredResult(LLMResult, Generic[T]):
    # LLMResult's last field has a default, so this one needs one too.
    parsed: Any = None
