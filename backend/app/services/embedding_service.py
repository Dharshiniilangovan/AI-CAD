from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import get_settings
from app.schemas.agents import Manifest

logger = logging.getLogger(__name__)

EMBED_TIMEOUT_S = 10.0
EMBEDDING_DIM = 768


def manifest_to_text(manifest: Manifest | dict[str, Any]) -> str:
    """summary + input/output names + tools + skills + tags, one per line."""
    m = manifest if isinstance(manifest, Manifest) else Manifest.model_validate(manifest)
    parts = [
        m.summary,
        *(f.name for f in m.inputs),
        *(f.name for f in m.outputs),
        *m.tools,
        *m.skills,
        *m.tags,
    ]
    return "\n".join(parts)


def embed_text(text: str) -> list[float] | None:
    """Embed via Ollama. Returns None (and logs a warning) on any failure; never raises."""
    s = get_settings()
    url = f"{s.ollama_base_url.rstrip('/')}/api/embeddings"
    try:
        resp = httpx.post(
            url, json={"model": s.embed_model, "prompt": text}, timeout=EMBED_TIMEOUT_S
        )
        resp.raise_for_status()
        vec = resp.json()["embedding"]
        if not isinstance(vec, list) or len(vec) != EMBEDDING_DIM:
            raise ValueError(
                f"expected a {EMBEDDING_DIM}-dimension embedding, got "
                f"{len(vec) if isinstance(vec, list) else type(vec).__name__}"
            )
        return [float(x) for x in vec]
    except Exception as exc:
        logger.warning("Embedding failed (%s): %s: %s", url, type(exc).__name__, exc)
        return None
