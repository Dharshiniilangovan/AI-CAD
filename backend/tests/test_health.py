from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import health
from app.main import app

client = TestClient(app)


def _ok() -> dict[str, Any]:
    return {"ok": True}


def _patch_all(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> None:
    for name in ("postgres", "neo4j", "minio", "ollama"):
        monkeypatch.setattr(health, f"check_{name}", overrides.get(name, _ok))


def test_health_all_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_all(monkeypatch)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert set(body["components"]) == {"postgres", "neo4j", "minio", "ollama"}
    assert all(c["ok"] for c in body["components"].values())


def test_health_degraded_when_ollama_down(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_all(monkeypatch, ollama=lambda: {"ok": False, "detail": "connection refused"})
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["components"]["ollama"] == {"ok": False, "detail": "connection refused"}
    assert body["components"]["postgres"]["ok"] is True


def test_health_survives_raising_check(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> dict[str, Any]:
        raise RuntimeError("db exploded")

    _patch_all(monkeypatch, postgres=boom)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["components"]["postgres"]["ok"] is False
    assert "db exploded" in body["components"]["postgres"]["detail"]


def test_health_check_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    monkeypatch.setattr(health, "CHECK_TIMEOUT_S", 0.1)

    def slow() -> dict[str, Any]:
        time.sleep(0.5)
        return {"ok": True}

    _patch_all(monkeypatch, neo4j=slow)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert "timed out" in body["components"]["neo4j"]["detail"]


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


def test_check_ollama_reports_models(monkeypatch: pytest.MonkeyPatch) -> None:
    tags = {"models": [{"name": "qwen3:8b"}, {"name": "nomic-embed-text:latest"}]}
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _FakeResponse(tags))
    result = health.check_ollama()
    assert result["ok"] is False
    assert result["models"] == {"qwen3:8b": True, "qwen3:4b": False, "nomic-embed-text": True}
    assert "qwen3:4b" in result["detail"]


def test_check_ollama_all_models_present(monkeypatch: pytest.MonkeyPatch) -> None:
    tags = {"models": [{"name": n} for n in ("qwen3:8b", "qwen3:4b", "nomic-embed-text:latest")]}
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _FakeResponse(tags))
    result = health.check_ollama()
    assert result["ok"] is True
    assert all(result["models"].values())
