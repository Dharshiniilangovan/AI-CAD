from __future__ import annotations

import uuid

from pydantic import BaseModel, Field

from app.models.enums import ModelTier


class LLMTestIn(BaseModel):
    tier: ModelTier
    prompt: str = Field(min_length=1)
    run_id: uuid.UUID | None = None
    think: bool | None = None


class LLMUsage(BaseModel):
    prompt_tokens: int | None
    completion_tokens: int | None
    duration_ms: float


class LLMTestOut(BaseModel):
    content: str
    thinking: str | None
    model: str
    usage: LLMUsage
