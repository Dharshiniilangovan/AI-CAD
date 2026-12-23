from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from functools import lru_cache
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.audit import events as ev
from app.audit.context import AuditContext
from app.config import Settings, get_settings
from app.llm.parsing import split_think
from app.llm.types import LLMError, LLMOutputError, LLMResult, LLMUnreachable, StructuredResult
from app.models.enums import EventStatus, ModelTier
from app.services import audit_service

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

CONNECT_TIMEOUT_S = 5.0
Message = dict[str, Any]


# Checks a reply that already matches the schema: (parsed, is_last_attempt) -> problems to send
# back to the model; an empty list accepts the reply.
Validate = Callable[[T, bool], list[str]]


class _ThinkRejected(LLMError):
    """Ollama refused the `think` field for this model."""


def _validation_summary(exc: ValidationError) -> str:
    parts = []
    for e in exc.errors():
        loc = ".".join(str(p) for p in e["loc"]) or "<root>"
        parts.append(f"{loc}: {e['msg']}")
    return "; ".join(parts)[:500]


class LLMClient:
    """Synchronous client for Ollama's native /api/chat. No network access at construction."""

    def __init__(
        self, settings: Settings | None = None, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._settings = settings
        self._transport = transport

    @property
    def settings(self) -> Settings:
        return self._settings or get_settings()

    # ------------------------------------------------------------ resolution

    def model_for(self, tier: ModelTier) -> str:
        s = self.settings
        return s.planner_model if tier == ModelTier.planner else s.worker_model

    def think_for(self, tier: ModelTier, think: bool | None) -> bool | None:
        if think is not None:
            return think
        s = self.settings
        return s.llm_think_planner if tier == ModelTier.planner else s.llm_think_worker

    # ------------------------------------------------------------------ http

    def _post(self, payload: dict[str, Any], read_timeout: float | None = None) -> dict[str, Any]:
        s = self.settings
        url = f"{s.ollama_base_url.rstrip('/')}/api/chat"
        read_s = s.llm_timeout_seconds if read_timeout is None else read_timeout
        timeout = httpx.Timeout(
            connect=CONNECT_TIMEOUT_S, read=read_s, write=30.0, pool=CONNECT_TIMEOUT_S
        )
        try:
            with httpx.Client(transport=self._transport, timeout=timeout) as http:
                resp = http.post(url, json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise LLMUnreachable(
                f"Could not reach Ollama at {s.ollama_base_url}: {type(exc).__name__}: {exc}"
            ) from exc
        except httpx.TimeoutException as exc:
            raise LLMError(
                f"Ollama did not answer within the timeout ({read_s:g}s read, "
                f"{CONNECT_TIMEOUT_S:g}s connect) for model {payload['model']}: "
                f"{type(exc).__name__}"
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMError(
                f"Could not reach Ollama at {s.ollama_base_url}: {type(exc).__name__}: {exc}"
            ) from exc

        if resp.status_code >= 400:
            try:
                detail = str(resp.json().get("error", resp.text))
            except ValueError:
                detail = resp.text
            detail = detail.strip()[:300]
            if resp.status_code == 400 and "think" in payload and "think" in detail.lower():
                raise _ThinkRejected(detail)
            raise LLMError(f"Ollama returned HTTP {resp.status_code} for {payload['model']}: {detail}")
        try:
            data = resp.json()
            if not isinstance(data.get("message"), dict):
                raise ValueError("no 'message' object")
            return data  # type: ignore[no-any-return]
        except ValueError as exc:
            raise LLMError(f"Ollama sent an unreadable response: {exc}") from exc

    def _post_with_think_fallback(
        self, payload: dict[str, Any], read_timeout: float | None = None
    ) -> tuple[dict[str, Any], bool]:
        """POST; if Ollama rejects `think`, retry once without it. Returns (data, fell_back)."""
        # Only a non-default timeout is passed on, so existing calls stay exactly as they were.
        extra: dict[str, Any] = {} if read_timeout is None else {"read_timeout": read_timeout}
        try:
            return self._post(payload, **extra), False
        except _ThinkRejected as exc:
            logger.warning(
                "Ollama rejected 'think' for %s (%s); retrying without it", payload["model"], exc
            )
            return self._post({k: v for k, v in payload.items() if k != "think"}, **extra), True

    # ------------------------------------------------------------------ core

    def _run(
        self,
        messages: list[Message],
        tier: ModelTier | str,
        temperature: float | None,
        think: bool | None,
        response_model: type[BaseModel] | None,
        audit: AuditContext | None,
        num_ctx: int | None = None,
        validate: Callable[[Any, bool], list[str]] | None = None,
        timeout: float | None = None,
        max_attempts: int | None = None,
    ) -> tuple[LLMResult, Any]:
        tier = ModelTier(tier)
        s = self.settings
        model = self.model_for(tier)
        think_flag = self.think_for(tier, think)
        temp = s.llm_temperature if temperature is None else temperature
        schema = response_model.model_json_schema() if response_model is not None else None
        options: dict[str, Any] = {"temperature": temp}
        if num_ctx is not None:
            options["num_ctx"] = num_ctx
        if max_attempts is None or response_model is None:
            max_attempts = 1 + (s.llm_max_retries if response_model is not None else 0)
        elif max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")

        convo: list[Message] = [dict(m) for m in messages]
        attempt_log: list[dict[str, Any]] = []
        thinking_parts: list[str] = []
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        duration_ms = 0.0
        last_error = ""
        last_content = ""
        last_data: dict[str, Any] = {}
        parsed: Any = None
        ok = False
        started = time.perf_counter()

        def add(a: int | None, b: int | None) -> int | None:
            return b if a is None else (a if b is None else a + b)

        try:
            for attempt in range(1, max_attempts + 1):
                payload: dict[str, Any] = {
                    "model": model,
                    "messages": convo,
                    "stream": False,
                    "options": options,
                }
                if think_flag is not None:
                    payload["think"] = think_flag
                if schema is not None:
                    payload["format"] = schema

                t0 = time.perf_counter()
                data, fell_back = self._post_with_think_fallback(payload, timeout)
                wall_ms = (time.perf_counter() - t0) * 1000
                total_ns = data.get("total_duration")
                attempt_ms = total_ns / 1e6 if isinstance(total_ns, (int, float)) else wall_ms
                duration_ms += attempt_ms
                prompt_tokens = add(prompt_tokens, data.get("prompt_eval_count"))
                completion_tokens = add(completion_tokens, data.get("eval_count"))

                msg = data["message"]
                content, thinking = split_think(msg.get("content") or "", msg.get("thinking"))
                if thinking:
                    thinking_parts.append(thinking)
                last_content, last_data = content, data
                entry: dict[str, Any] = {
                    "attempt": attempt,
                    "ok": True,
                    "error": None,
                    "completion_tokens": data.get("eval_count"),
                    "duration_ms": round(attempt_ms, 1),
                    "think_fallback": fell_back,
                }

                if response_model is None:
                    attempt_log.append(entry)
                    ok = True
                    break
                try:
                    if not content:
                        raise ValueError("the reply was empty")
                    candidate = response_model.model_validate_json(content)
                except (ValidationError, ValueError) as exc:
                    last_error = (
                        _validation_summary(exc) if isinstance(exc, ValidationError) else str(exc)
                    )
                    feedback = (
                        f"Your previous reply was not valid: {last_error}. "
                        "Reply again with ONLY a JSON object that matches the schema."
                    )
                else:
                    problems = validate(candidate, attempt == max_attempts) if validate else []
                    if not problems:
                        parsed = candidate
                        attempt_log.append(entry)
                        ok = True
                        break
                    last_error = "; ".join(problems)
                    feedback = (
                        "Your previous reply matched the schema but was rejected:\n"
                        + "\n".join(f"- {p}" for p in problems)
                        + "\nFix every point and reply again with the complete, corrected JSON object."
                    )
                entry.update(ok=False, error=last_error)
                attempt_log.append(entry)
                convo = convo + [
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": feedback},
                ]
            if not ok:
                raise LLMOutputError(
                    f"Structured output from {model} failed after {len(attempt_log)} "
                    f"attempt(s): {last_error}"
                )
        except Exception as exc:  # LLMError, or whatever the caller's `validate` raised
            self._audit(
                audit, tier, model, think_flag, temp, messages, schema, response_model,
                status=EventStatus.error,
                thinking="\n\n".join(thinking_parts) or None,
                output={"error": str(exc), "content": last_content or None},
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                duration_ms=duration_ms or (time.perf_counter() - started) * 1000,
                attempt_log=attempt_log, num_ctx=num_ctx,
            )
            if isinstance(exc, LLMError):
                exc.completed_attempts = len(attempt_log)
            raise

        joined = (
            thinking_parts[0]
            if len(thinking_parts) == 1
            else "\n\n".join(f"--- attempt {i} ---\n{t}" for i, t in enumerate(thinking_parts, 1))
        ) if thinking_parts else None
        result: LLMResult
        kwargs: dict[str, Any] = dict(
            content=last_content,
            thinking=joined,
            model=model,
            tier=tier,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_duration_ms=round(duration_ms, 1),
            attempts=len(attempt_log),
            raw=last_data,
        )
        result = (
            StructuredResult(parsed=parsed, **kwargs) if response_model is not None else LLMResult(**kwargs)
        )
        output: dict[str, Any] = {"content": last_content}
        if parsed is not None:
            output["parsed"] = parsed.model_dump(mode="json")
        self._audit(
            audit, tier, model, think_flag, temp, messages, schema, response_model,
            status=EventStatus.ok, thinking=joined, output=output,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            duration_ms=duration_ms, attempt_log=attempt_log, num_ctx=num_ctx,
        )
        return result, parsed

    @staticmethod
    def _audit(
        audit: AuditContext | None,
        tier: ModelTier,
        model: str,
        think: bool | None,
        temperature: float,
        messages: list[Message],
        schema: dict[str, Any] | None,
        response_model: type[BaseModel] | None,
        *,
        status: EventStatus,
        thinking: str | None,
        output: Any,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        duration_ms: float,
        attempt_log: list[dict[str, Any]],
        num_ctx: int | None,
    ) -> None:
        if audit is None:
            return
        audit_service.record(
            audit.session,
            ev.LLM_CALL,
            audit.actor,
            run_id=audit.run_id,
            parent_event_id=audit.parent_event_id,
            subject_type="model",
            subject_id=model,
            status=status,
            inputs={
                "messages": messages,
                "tier": tier.value,
                "think": think,
                "temperature": temperature,
                "response_schema": response_model.__name__ if response_model else None,
                **({} if num_ctx is None else {"num_ctx": num_ctx}),
            },
            reasoning=thinking,
            output=output,
            metadata={
                "model": model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "duration_ms": round(duration_ms, 1),
                "attempts": len(attempt_log),
                "attempt_log": attempt_log,
            },
        )

    # ---------------------------------------------------------------- public

    def chat(
        self,
        messages: list[Message],
        tier: ModelTier | str,
        temperature: float | None = None,
        think: bool | None = None,
        audit: AuditContext | None = None,
    ) -> LLMResult:
        result, _ = self._run(messages, tier, temperature, think, None, audit)
        return result

    def chat_structured(
        self,
        messages: list[Message],
        tier: ModelTier | str,
        response_model: type[T],
        temperature: float | None = None,
        think: bool | None = None,
        audit: AuditContext | None = None,
        num_ctx: int | None = None,
        validate: Validate[T] | None = None,
        timeout: float | None = None,
        max_attempts: int | None = None,
    ) -> StructuredResult[T]:
        """`num_ctx` sets Ollama's context window for this call (its default silently drops the
        start of longer prompts). `validate(parsed, is_last_attempt)` returns problems to send back;
        schema errors and these problems share the same retry limit and the same audit event.
        `timeout` is the read timeout of each attempt in seconds (default: `llm_timeout_seconds`).
        `max_attempts` replaces the default limit (1 + `llm_max_retries`) for this call."""
        result, _ = self._run(
            messages, tier, temperature, think, response_model, audit, num_ctx, validate, timeout,
            max_attempts,
        )
        assert isinstance(result, StructuredResult)
        return result


@lru_cache
def get_llm_client() -> LLMClient:
    return LLMClient()
