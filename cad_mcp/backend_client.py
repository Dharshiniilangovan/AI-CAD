"""Registers a finished export with the backend (POST /api/v1/designs/ingest)."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from cad_mcp.config import backend_url

logger = logging.getLogger(__name__)

INGEST_PATH = "/api/v1/designs/ingest"
TIMEOUT_SECONDS = 15.0
# Pause before the 2nd and 3rd attempt.
BACKOFF_SECONDS = (0.5, 1.5)
HEADERS = {"X-Actor": "cad-mcp", "X-Actor-Type": "system"}


class BackendRejected(RuntimeError):
    """The backend refused the export (4xx). Definitive: retrying cannot help."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class BackendUnavailable(RuntimeError):
    """No usable answer after the retries (connection error, timeout or 5xx).

    Ambiguous: the backend may have registered the export before the connection broke."""

    def __init__(self, message: str, attempts: int) -> None:
        super().__init__(message)
        self.attempts = attempts


def error_message(response: httpx.Response) -> str:
    """The backend's own message: {"detail": "..."} or FastAPI's list of validation errors."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, str) and detail:
        return detail
    if isinstance(detail, list) and detail:
        parts = []
        for item in detail:
            if isinstance(item, dict):
                where = ".".join(str(p) for p in item.get("loc", []) if p != "body")
                parts.append(f"{where}: {item.get('msg')}" if where else str(item.get("msg")))
            else:
                parts.append(str(item))
        return "; ".join(parts)
    return response.text.strip()[:500] or f"HTTP {response.status_code}"


class BackendClient:
    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        backoff: Sequence[float] = BACKOFF_SECONDS,
    ) -> None:
        self._url = base_url.rstrip("/") + INGEST_PATH
        self._transport = transport
        self._sleep = sleep
        self._backoff = tuple(backoff)

    @classmethod
    def from_env(cls) -> "BackendClient":
        return cls(backend_url())

    def ingest(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST the export. Raises BackendRejected on 4xx, BackendUnavailable otherwise."""
        attempts = len(self._backoff) + 1
        reason = ""
        for attempt in range(1, attempts + 1):
            try:
                with httpx.Client(timeout=TIMEOUT_SECONDS, transport=self._transport) as client:
                    response = client.post(self._url, json=payload, headers=HEADERS)
            except httpx.TransportError as exc:  # connection errors and timeouts
                reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            else:
                if response.is_success:
                    return dict(response.json())
                if 400 <= response.status_code < 500:
                    raise BackendRejected(response.status_code, error_message(response))
                reason = f"HTTP {response.status_code}: {error_message(response)}"
                if response.status_code < 500:  # a redirect or the like: not worth repeating
                    raise BackendUnavailable(
                        f"the backend answered with an unexpected {reason}", attempt
                    )
            logger.warning("backend ingest attempt %d/%d failed: %s", attempt, attempts, reason)
            if attempt < attempts:
                self._sleep(self._backoff[attempt - 1])
        raise BackendUnavailable(
            f"the backend at {self._url} did not accept the export after {attempts} attempts "
            f"(last error: {reason})",
            attempts,
        )
