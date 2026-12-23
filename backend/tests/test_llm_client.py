from __future__ import annotations

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.audit.actor import Actor
from app.audit.context import AuditContext
from app.config import Settings
from app.llm import LLMClient, LLMError, StructuredResult
from app.llm.parsing import split_think
from app.models.enums import EventStatus, ModelTier
from app.services import audit_service, run_service
from tests.conftest import make_llm, ollama_reply


class Answer(BaseModel):
    answer: int


MSGS = [{"role": "user", "content": "What is 2+3?"}]


# ------------------------------------------------------------------- config


def test_default_config_values() -> None:
    f = Settings.model_fields
    assert f["llm_timeout_seconds"].default == 120
    assert f["llm_max_retries"].default == 2
    assert f["llm_temperature"].default == 0.2
    assert f["llm_think_planner"].default is True
    assert f["llm_think_worker"].default is True  # changed from false by decision


def test_constructing_client_does_no_io() -> None:
    client, fake = make_llm()
    assert fake.requests == []
    assert client.model_for(ModelTier.worker) == "qwen3:4b"


# --------------------------------------------------------------- plain chat


def test_chat_success_with_thinking_and_usage() -> None:
    client, fake = make_llm(ollama_reply("pong", thinking="user wants pong", eval_count=7))
    r = client.chat(MSGS, ModelTier.worker)
    assert r.content == "pong"
    assert r.thinking == "user wants pong"
    assert (r.model, r.tier, r.attempts) == ("qwen3:4b", ModelTier.worker, 1)
    assert (r.prompt_tokens, r.completion_tokens) == (17, 7)
    assert r.total_duration_ms == 2000.0  # 2_000_000_000 ns
    assert r.raw["done"] is True

    body = fake.requests[0]
    assert fake.urls[0] == "http://ollama.test/api/chat"
    assert body["model"] == "qwen3:4b" and body["stream"] is False
    assert body["messages"] == MSGS and body["options"] == {"temperature": 0.2}
    assert "format" not in body


def test_duration_falls_back_to_wall_clock() -> None:
    client, _ = make_llm(ollama_reply(total_duration_ns=None, prompt_eval_count=None, eval_count=None))
    r = client.chat(MSGS, "worker")
    assert r.total_duration_ms >= 0 and isinstance(r.total_duration_ms, float)
    assert r.prompt_tokens is None and r.completion_tokens is None


def test_per_tier_model_and_think_defaults_and_overrides() -> None:
    client, fake = make_llm(*[ollama_reply()] * 5, llm_think_worker=True, llm_think_planner=True)
    client.chat(MSGS, ModelTier.planner)
    client.chat(MSGS, ModelTier.worker)
    client.chat(MSGS, ModelTier.worker, think=False)
    client.chat(MSGS, ModelTier.planner, think=False, temperature=0.9)
    client.chat(MSGS, "worker")
    sent = [(b["model"], b["think"]) for b in fake.requests]
    assert sent == [
        ("qwen3:8b", True),
        ("qwen3:4b", True),
        ("qwen3:4b", False),
        ("qwen3:8b", False),
        ("qwen3:4b", True),
    ]
    assert fake.requests[3]["options"]["temperature"] == 0.9


def test_think_defaults_follow_settings() -> None:
    client, fake = make_llm(ollama_reply(), ollama_reply(), llm_think_planner=False, llm_think_worker=False)
    client.chat(MSGS, ModelTier.planner)
    client.chat(MSGS, ModelTier.worker)
    assert [b["think"] for b in fake.requests] == [False, False]


@pytest.mark.parametrize(
    "content,thinking,expect_content,expect_thinking",
    [
        ("<think>plan it</think>pong", None, "pong", "plan it"),
        ("<think>a</think>x<think>b</think>pong", None, "xpong", "a\n\nb"),
        ("reasoning here\n</think>\n\npong", None, "pong", "reasoning here"),  # qwen3:4b think=false
        ("<think>open\nreasoning</think>\n\npong", "field", "pong", "field\n\nopen\nreasoning"),
        ("half done reasoning<think>cut off", None, "half done reasoning", "cut off"),
        ("plain answer", None, "plain answer", None),
        ("plain", "from field", "plain", "from field"),
    ],
)
def test_split_think(content, thinking, expect_content, expect_thinking) -> None:
    assert split_think(content, thinking) == (expect_content, expect_thinking)


def test_chat_strips_orphan_think_tag_from_content() -> None:
    raw = "Hmm, the user wants pong. Just output it.\n</think>\n\npong"
    client, _ = make_llm(ollama_reply(raw))
    r = client.chat(MSGS, "worker", think=False)
    assert r.content == "pong"
    assert r.thinking == "Hmm, the user wants pong. Just output it."


def test_think_rejected_retries_once_without_think() -> None:
    err = httpx.Response(400, json={"error": '"qwen3:4b" does not support thinking'})
    client, fake = make_llm(err, ollama_reply("pong"))
    r = client.chat(MSGS, "worker")
    assert r.content == "pong" and r.attempts == 1
    assert "think" in fake.requests[0] and "think" not in fake.requests[1]


def test_other_400_is_not_treated_as_think_rejection() -> None:
    client, fake = make_llm(httpx.Response(400, json={"error": "bad request: something else"}))
    with pytest.raises(LLMError, match="HTTP 400.*something else"):
        client.chat(MSGS, "worker")
    assert len(fake.requests) == 1


# ------------------------------------------------------------------ errors


def test_network_error_becomes_llm_error() -> None:
    client, _ = make_llm(httpx.ConnectError("connection refused"))
    with pytest.raises(LLMError, match="Could not reach Ollama at http://ollama.test"):
        client.chat(MSGS, "worker")


def test_timeout_becomes_llm_error() -> None:
    client, _ = make_llm(httpx.ReadTimeout("slow"), llm_timeout_seconds=7)
    with pytest.raises(LLMError, match="did not answer within the timeout \\(7s read"):
        client.chat(MSGS, "worker")


def test_http_error_status_becomes_llm_error() -> None:
    client, _ = make_llm(httpx.Response(404, json={"error": "model 'qwen3:4b' not found"}))
    with pytest.raises(LLMError, match="HTTP 404.*not found"):
        client.chat(MSGS, "worker")


def test_garbage_response_becomes_llm_error() -> None:
    client, _ = make_llm(httpx.Response(200, text="not json"), httpx.Response(200, json={"x": 1}))
    with pytest.raises(LLMError, match="unreadable"):
        client.chat(MSGS, "worker")
    with pytest.raises(LLMError, match="unreadable"):
        client.chat(MSGS, "worker")


# --------------------------------------------------------------- structured


def test_structured_success_sends_schema() -> None:
    client, fake = make_llm(ollama_reply('{"answer": 5}', thinking="2+3=5"))
    r = client.chat_structured(MSGS, ModelTier.planner, Answer)
    assert isinstance(r, StructuredResult)
    assert r.parsed == Answer(answer=5) and r.content == '{"answer": 5}'
    assert r.thinking == "2+3=5" and r.attempts == 1
    assert fake.requests[0]["format"] == Answer.model_json_schema()


def test_structured_retry_on_invalid_json_then_success() -> None:
    client, fake = make_llm(
        ollama_reply("here you go: nope", prompt_eval_count=10, eval_count=4, thinking="t1"),
        ollama_reply('{"answer": 5}', prompt_eval_count=30, eval_count=6, thinking="t2"),
    )
    r = client.chat_structured(MSGS, "worker", Answer)
    assert r.parsed.answer == 5 and r.attempts == 2
    assert (r.prompt_tokens, r.completion_tokens) == (40, 10)  # summed across attempts
    assert r.total_duration_ms == 4000.0
    assert "attempt 1" in r.thinking and "t1" in r.thinking and "t2" in r.thinking

    retry = fake.requests[1]["messages"]
    assert retry[: len(MSGS)] == MSGS
    assert retry[-2] == {"role": "assistant", "content": "here you go: nope"}
    assert retry[-1]["role"] == "user"
    assert "not valid" in retry[-1]["content"] and "Invalid JSON" in retry[-1]["content"]
    assert len(MSGS) == 1  # caller's list untouched


def test_structured_retry_message_contains_validation_error() -> None:
    client, fake = make_llm(ollama_reply('{"answer": "five"}'), ollama_reply('{"answer": 5}'))
    r = client.chat_structured(MSGS, "worker", Answer)
    assert r.parsed.answer == 5
    last = fake.requests[1]["messages"][-1]["content"]
    assert "answer" in last and "integer" in last  # pydantic: "Input should be a valid integer..."


def test_structured_failure_after_retries_raises() -> None:
    client, fake = make_llm(*[ollama_reply('{"answer": "no"}')] * 3)
    with pytest.raises(LLMError) as exc:
        client.chat_structured(MSGS, "worker", Answer)
    msg = str(exc.value)
    assert "3 attempt" in msg and "answer" in msg and "qwen3:4b" in msg
    assert len(fake.requests) == 3  # 1 + LLM_MAX_RETRIES(2)


def test_structured_respects_max_retries_setting() -> None:
    client, fake = make_llm(ollama_reply("bad"), llm_max_retries=0)
    with pytest.raises(LLMError, match="1 attempt"):
        client.chat_structured(MSGS, "worker", Answer)
    assert len(fake.requests) == 1


def test_structured_empty_reply_is_retried() -> None:
    client, _ = make_llm(ollama_reply(""), ollama_reply('{"answer": 1}'))
    assert client.chat_structured(MSGS, "worker", Answer).parsed.answer == 1


def test_structured_strips_think_before_parsing() -> None:
    client, _ = make_llm(ollama_reply('thinking...\n</think>\n{"answer": 5}'))
    r = client.chat_structured(MSGS, "worker", Answer)
    assert r.parsed.answer == 5 and r.thinking == "thinking..."


def test_network_error_not_retried_in_structured_mode() -> None:
    client, fake = make_llm(httpx.ConnectError("down"), ollama_reply('{"answer": 5}'))
    with pytest.raises(LLMError, match="Could not reach"):
        client.chat_structured(MSGS, "worker", Answer)
    assert len(fake.requests) == 1


# -------------------------------------------------------------------- audit


def _ctx(session: Session, name: str = "tester") -> tuple[AuditContext, object]:
    run = run_service.create_run(session, "llm audit test")
    return AuditContext(session, run.id, None, Actor.user(name)), run


def _llm_events(session: Session, run_id):
    return audit_service.list_events(session, run_id=run_id, event_type="llm.call")


def test_audit_records_ok_call(session: Session) -> None:
    ctx, run = _ctx(session)
    client, _ = make_llm(ollama_reply("pong", thinking="thought", prompt_eval_count=11, eval_count=3))
    client.chat(MSGS, ModelTier.planner, audit=ctx)

    (e,) = _llm_events(session, run.id)
    assert e.status == EventStatus.ok
    assert (e.actor_type.value, e.actor_name) == ("user", "tester")
    assert (e.subject_type, e.subject_id) == ("model", "qwen3:8b")
    assert e.inputs["messages"] == MSGS
    assert e.inputs["tier"] == "planner" and e.inputs["think"] is True
    assert e.inputs["response_schema"] is None and e.inputs["temperature"] == 0.2
    assert e.reasoning == "thought"
    assert e.output == {"content": "pong"}
    m = e.event_metadata
    assert (m["model"], m["prompt_tokens"], m["completion_tokens"], m["attempts"]) == ("qwen3:8b", 11, 3, 1)
    assert m["duration_ms"] == 2000.0 and m["attempt_log"][0]["ok"] is True
    assert audit_service.verify_chain(session)["ok"]


def test_audit_structured_retry_is_one_event_with_attempt_log(session: Session) -> None:
    ctx, run = _ctx(session)
    client, _ = make_llm(ollama_reply("junk"), ollama_reply('{"answer": 5}'))
    client.chat_structured(MSGS, "worker", Answer, audit=ctx)
    (e,) = _llm_events(session, run.id)
    assert e.status == EventStatus.ok
    assert e.inputs["response_schema"] == "Answer"
    assert e.output["parsed"] == {"answer": 5}
    log = e.event_metadata["attempt_log"]
    assert [a["ok"] for a in log] == [False, True] and "Invalid JSON" in log[0]["error"]
    assert e.event_metadata["attempts"] == 2


def test_audit_records_error_before_reraising(session: Session) -> None:
    ctx, run = _ctx(session)
    client, _ = make_llm(*[ollama_reply("nope")] * 3)
    with pytest.raises(LLMError):
        client.chat_structured(MSGS, "worker", Answer, audit=ctx)
    (e,) = _llm_events(session, run.id)
    assert e.status == EventStatus.error
    assert "failed after 3 attempt" in e.output["error"]
    assert e.event_metadata["attempts"] == 3


def test_audit_records_network_error(session: Session) -> None:
    ctx, run = _ctx(session)
    client, _ = make_llm(httpx.ConnectError("down"))
    with pytest.raises(LLMError):
        client.chat(MSGS, "worker", audit=ctx)
    (e,) = _llm_events(session, run.id)
    assert e.status == EventStatus.error and "Could not reach" in e.output["error"]
    assert e.reasoning is None


def test_no_audit_means_no_events(session: Session) -> None:
    client, _ = make_llm(ollama_reply())
    client.chat(MSGS, "worker")
    assert audit_service.list_events(session, event_type="llm.call") == []


def test_parent_event_link(session: Session) -> None:
    ctx, run = _ctx(session)
    parent = audit_service.list_events(session, run_id=run.id)[0]
    child_ctx = AuditContext(session, run.id, parent.id, ctx.actor)
    client, _ = make_llm(ollama_reply())
    client.chat(MSGS, "worker", audit=child_ctx)
    (e,) = _llm_events(session, run.id)
    assert e.parent_event_id == parent.id


@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ConnectTimeout("no route")])
def test_ollama_down_is_unreachable(exc: Exception) -> None:
    from app.llm import LLMUnreachable

    client, _ = make_llm(exc)
    with pytest.raises(LLMUnreachable, match="Could not reach Ollama"):
        client.chat_structured([{"role": "user", "content": "q"}], ModelTier.worker, Answer)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), httpx.Response(500, json={"error": "boom"})])
def test_a_read_timeout_or_http_error_is_not_unreachable_and_counts_attempts(failure: object) -> None:
    from app.llm import LLMUnreachable

    bad = ollama_reply('{"nope": 1}')
    client, _ = make_llm(bad, failure)
    with pytest.raises(LLMError) as info:
        client.chat_structured([{"role": "user", "content": "q"}], ModelTier.worker, Answer)
    assert not isinstance(info.value, LLMUnreachable) and info.value.completed_attempts == 1


def test_max_attempts_replaces_the_default_limit() -> None:
    from app.llm import LLMOutputError

    bad = ollama_reply('{"nope": 1}')
    client, fake = make_llm(bad, bad, bad)
    with pytest.raises(LLMOutputError, match="after 1 attempt"):
        client.chat_structured([{"role": "user", "content": "q"}], ModelTier.worker, Answer, max_attempts=1)
    assert len(fake.requests) == 1
