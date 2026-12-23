"""End-to-end suite: drives the RUNNING platform over HTTP with the real models.

Never touches the test database or the app in-process. Selected only with `-m e2e` (make e2e);
a plain `pytest` skips it. The base URL is E2E_BASE_URL (default http://backend:8000, the dev
backend as seen from a one-off container on the Compose network).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from e2e_support import ACTOR, BASE_URL, HTTP_TIMEOUT, Api

# (scenario, outcome, seconds, note) per scenario, printed at the end of the session.
LATENCIES: list[tuple[str, str, float, str]] = []


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if "e2e" in (config.getoption("markexpr") or ""):
        return
    skip = pytest.mark.skip(reason="end-to-end against the running stack: run with -m e2e (make e2e)")
    for item in items:
        if item.get_closest_marker("e2e"):
            item.add_marker(skip)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[Any]) -> Iterator[None]:
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and item.get_closest_marker("e2e"):
        LATENCIES.append((item.name, report.outcome, report.duration, getattr(item, "e2e_note", "")))


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if not LATENCIES:
        return
    terminalreporter.section("e2e latencies")
    for name, result, seconds, note in LATENCIES:
        terminalreporter.write_line(f"{name:<55} {result:<8} {seconds:7.1f} s  {note}")


@pytest.fixture(scope="session")
def api() -> Iterator[Api]:
    headers = {"X-Actor": ACTOR, "X-Actor-Type": "system"}
    with httpx.Client(base_url=BASE_URL, headers=headers, timeout=HTTP_TIMEOUT) as client:
        a = Api(client)
        a.wait_healthy()
        yield a


@pytest.fixture(scope="session")
def state() -> dict[str, Any]:
    """Facts later scenarios use (ids made by earlier ones)."""
    return {}
