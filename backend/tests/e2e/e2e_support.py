"""Helpers for the end-to-end suite (imported by conftest.py and test_platform.py)."""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

BASE_URL = os.environ.get("E2E_BASE_URL", "http://backend:8000").rstrip("/")
ACTOR = "e2e-suite"
HTTP_TIMEOUT = 300.0  # the factory request is synchronous (about a minute with the real models)
RUN_TIMEOUT = 600.0  # one orchestrator run, end to end
TERMINAL = {"succeeded", "succeeded_with_flags", "failed_validation", "blocked", "failed"}


class Api:
    """A thin httpx wrapper: every call is checked for its expected status."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def request(self, method: str, path: str, expect: int | tuple[int, ...] = 200, **kw: Any) -> Any:
        r = self.client.request(method, path, **kw)
        allowed = (expect,) if isinstance(expect, int) else expect
        assert r.status_code in allowed, f"{method} {path} -> {r.status_code}: {r.text[:800]}"
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r

    def get(self, path: str, **kw: Any) -> Any:
        return self.request("GET", path, **kw)

    def post(self, path: str, json: Any = None, expect: int | tuple[int, ...] = 200, **kw: Any) -> Any:
        return self.request("POST", path, expect=expect, json=json, **kw)

    def wait_healthy(self, timeout: float = 180.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                r = self.client.get("/health", timeout=10)
                if r.status_code == 200 and r.json()["components"]["postgres"]["ok"]:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(2)
        raise AssertionError(f"backend not healthy within {timeout:.0f} s")

    def start_run(self, prompt: str, design_id: str | None = None, version: int | None = None) -> str:
        body: dict[str, Any] = {"prompt": prompt}
        if design_id is not None:
            body |= {"design_id": design_id, "design_version": version}
        return self.post("/api/v1/orchestrator/runs", body, expect=202)["run_id"]

    def wait_run(self, run_id: str, timeout: float = RUN_TIMEOUT) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                run = self.get(f"/api/v1/orchestrator/runs/{run_id}")
            except httpx.TransportError:  # the backend is restarting
                time.sleep(2)
                continue
            if run["status"] in TERMINAL:
                return run
            time.sleep(2)
        raise AssertionError(f"run {run_id} not terminal within {timeout:.0f} s")
