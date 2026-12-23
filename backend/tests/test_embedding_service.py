from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from app.schemas.agents import IOField, Manifest
from app.services import embedding_service as es

pytestmark = pytest.mark.real_embed


class _Resp:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self._payload, self.status_code = payload, status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("boom", request=None, response=None)  # type: ignore[arg-type]

    def json(self) -> Any:
        return self._payload


def test_manifest_to_text_order_and_content() -> None:
    m = Manifest(
        summary="Summary line",
        inputs=[IOField(name="in1", type="n"), IOField(name="in2", type="n")],
        outputs=[IOField(name="out1", type="o")],
        tools=["t1"],
        skills=["s1"],
        tags=["g1", "g2"],
    )
    assert es.manifest_to_text(m).split("\n") == [
        "Summary line", "in1", "in2", "out1", "t1", "s1", "g1", "g2",
    ]
    assert es.manifest_to_text(m.model_dump()) == es.manifest_to_text(m)


def test_embed_text_success(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_post(url: str, json: dict, timeout: float) -> _Resp:
        seen.update(url=url, json=json, timeout=timeout)
        return _Resp({"embedding": [0.5] * 768})

    monkeypatch.setattr(httpx, "post", fake_post)
    vec = es.embed_text("hello")
    assert vec == [0.5] * 768
    assert seen["url"].endswith("/api/embeddings")
    assert seen["json"] == {"model": "nomic-embed-text", "prompt": "hello"}
    assert seen["timeout"] == 10.0


@pytest.mark.parametrize(
    "boom",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        ValueError("weird"),
    ],
)
def test_embed_text_returns_none_on_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, boom: Exception
) -> None:
    def raiser(*a: Any, **k: Any) -> None:
        raise boom

    monkeypatch.setattr(httpx, "post", raiser)
    with caplog.at_level(logging.WARNING):
        assert es.embed_text("x") is None
    assert "Embedding failed" in caplog.text


@pytest.mark.parametrize(
    "resp",
    [_Resp({}), _Resp({"embedding": [1.0] * 10}), _Resp({"embedding": "no"}), _Resp({}, status=500)],
)
def test_embed_text_none_on_bad_response(monkeypatch: pytest.MonkeyPatch, resp: _Resp) -> None:
    monkeypatch.setattr(httpx, "post", lambda *a, **k: resp)
    assert es.embed_text("x") is None
