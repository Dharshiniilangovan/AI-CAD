"""Settings read from the environment. Nothing here touches the network."""
from __future__ import annotations

import os

DEFAULT_BACKEND_URL = "http://backend:8000"


def backend_url() -> str:
    """Base URL of the ai-cad backend (BACKEND_URL)."""
    return os.environ.get("BACKEND_URL", "").strip() or DEFAULT_BACKEND_URL
