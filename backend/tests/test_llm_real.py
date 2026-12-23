"""Opt-in tests against the real Ollama. Run with:

    docker compose exec backend pytest -q -m real_llm
"""
from __future__ import annotations

import pytest
from pydantic import BaseModel

from app.llm import LLMClient
from app.models.enums import ModelTier

pytestmark = pytest.mark.real_llm


class Answer(BaseModel):
    answer: int


PROMPT = [{"role": "user", "content": "What is 2+3? Respond as JSON."}]


@pytest.mark.parametrize("tier", [ModelTier.worker, ModelTier.planner])
def test_real_structured_output(tier: ModelTier) -> None:
    r = LLMClient().chat_structured(PROMPT, tier, Answer)
    assert r.parsed.answer == 5
    assert r.prompt_tokens and r.completion_tokens and r.total_duration_ms > 0


def test_real_plain_chat_worker() -> None:
    r = LLMClient().chat([{"role": "user", "content": "Reply with the single word: pong"}], ModelTier.worker)
    assert "pong" in r.content.lower()
    assert "</think>" not in r.content and "<think>" not in r.content
    assert r.model == "qwen3:4b"
