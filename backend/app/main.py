from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import storage
from app.api.health import router as health_router
from app.api.v1 import router as v1_router
from app.config import get_settings
from app.graph import get_driver
from app.graph.schema import ensure_schema_once
from app.rules import RulesError
from app.services import orchestrator_service
from app.services.errors import ServiceError

logger = logging.getLogger(__name__)

BUCKET_RETRIES = 30
BUCKET_RETRY_DELAY_S = 1.0


async def ensure_bucket_with_retries(
    retries: int = BUCKET_RETRIES, delay_s: float = BUCKET_RETRY_DELAY_S
) -> bool:
    """Try storage.ensure_bucket() up to `retries` times, `delay_s` apart.

    Never raises: returns False (after logging a warning) if every attempt fails.
    """
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            await asyncio.to_thread(storage.ensure_bucket)
            logger.info("MinIO bucket ready (attempt %d)", attempt)
            return True
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                await asyncio.sleep(delay_s)
    logger.warning(
        "Could not ensure MinIO bucket after %d attempts: %s: %s. Continuing without it.",
        retries,
        type(last_exc).__name__,
        last_exc,
    )
    return False


async def ensure_graph_schema() -> bool:
    """Create the Neo4j constraints/indexes. Never raises: the app runs without Neo4j, and the
    graph builder retries this before its first write."""
    try:
        await asyncio.to_thread(lambda: ensure_schema_once(get_driver()))
        logger.info("Neo4j constraints and indexes ready")
        return True
    except Exception as exc:
        logger.warning(
            "Could not create the Neo4j schema: %s: %s. Continuing without it.",
            type(exc).__name__,
            exc,
        )
        return False


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await ensure_bucket_with_retries()
    await ensure_graph_schema()
    await recover_orchestrator_runs()
    yield
    orchestrator_service.shutdown()


async def recover_orchestrator_runs() -> list[str]:
    """Runs cut off by the last restart are marked failed (resumable), never left `executing`."""
    try:
        recovered = await asyncio.to_thread(orchestrator_service.recover_interrupted)
    except Exception as exc:
        logger.warning(
            "Could not check for interrupted orchestrator runs: %s: %s", type(exc).__name__, exc
        )
        return []
    if recovered:
        logger.warning("Marked %d interrupted orchestrator run(s) failed: %s", len(recovered), recovered)
    return [str(r) for r in recovered]


def create_app() -> FastAPI:
    app = FastAPI(title="ai-cad", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=get_settings().cors_origin_list,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(health_router)
    app.include_router(v1_router, prefix="/api/v1")

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    @app.exception_handler(RulesError)
    async def _rules_error(_: Request, exc: RulesError) -> JSONResponse:
        """A broken rules file is an operator's problem, not the caller's: 503 until it is fixed."""
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    return app


app = create_app()
