from __future__ import annotations

import asyncio
from typing import Any, Callable

import httpx
from fastapi import APIRouter
from sqlalchemy import text

from app.config import get_settings
from app.db import get_engine
from app.graph import get_driver, verify_connectivity
from app.storage import ensure_bucket, get_s3_client

router = APIRouter()

CHECK_TIMEOUT_S = 3.0

Component = dict[str, Any]


def check_postgres() -> Component:
    with get_engine().connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"ok": True}


def check_neo4j() -> Component:
    driver = get_driver()
    verify_connectivity(driver)
    with driver.session() as session:
        session.run("RETURN 1").consume()
    return {"ok": True}


def check_minio() -> Component:
    bucket = get_settings().minio_bucket
    ensure_bucket(bucket)
    get_s3_client().head_bucket(Bucket=bucket)
    return {"ok": True}


def _model_present(model: str, available: set[str]) -> bool:
    # Ollama lists untagged models as "<name>:latest".
    return model in available or (":" not in model and f"{model}:latest" in available)


def check_ollama() -> Component:
    s = get_settings()
    url = f"{s.ollama_base_url.rstrip('/')}/api/tags"
    resp = httpx.get(url, timeout=CHECK_TIMEOUT_S)
    resp.raise_for_status()
    available = {m.get("name", "") for m in resp.json().get("models", [])}
    models = {m: _model_present(m, available) for m in s.ollama_models}
    missing = [m for m, present in models.items() if not present]
    result: Component = {"ok": not missing, "models": models}
    if missing:
        result["detail"] = "missing models: " + ", ".join(missing) + " (ollama pull <model>)"
    return result


async def _run_check(fn: Callable[[], Component]) -> Component:
    """Run a blocking check in a thread with a hard timeout; never raises."""
    try:
        result = await asyncio.wait_for(asyncio.to_thread(fn), timeout=CHECK_TIMEOUT_S)
        return result
    except asyncio.TimeoutError:
        return {"ok": False, "detail": f"timed out after {CHECK_TIMEOUT_S:g}s"}
    except Exception as exc:  # a failing dependency must never crash the app
        detail = str(exc).strip() or type(exc).__name__
        return {"ok": False, "detail": f"{type(exc).__name__}: {detail}"[:300]}


@router.get("/health")
async def health() -> dict[str, Any]:
    # Looked up at call time so tests can monkeypatch the individual checks.
    checks: dict[str, Callable[[], Component]] = {
        "postgres": check_postgres,
        "neo4j": check_neo4j,
        "minio": check_minio,
        "ollama": check_ollama,
    }
    results = await asyncio.gather(*(_run_check(fn) for fn in checks.values()))
    components = dict(zip(checks.keys(), results))
    status = "ok" if all(c.get("ok") is True for c in components.values()) else "degraded"
    return {"status": status, "components": components}
