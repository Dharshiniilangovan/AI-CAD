from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import (
    agent_factory,
    agents,
    artifacts,
    audit,
    context,
    designs,
    graph,
    guardrails,
    llm,
    orchestrator,
    plans,
    registry,
    rules,
    runs,
    validation,
)

router = APIRouter()
router.include_router(context.router)
router.include_router(registry.router)
router.include_router(agents.router)
router.include_router(runs.router)
router.include_router(audit.router)
router.include_router(llm.router)
router.include_router(designs.router)
router.include_router(artifacts.router)
router.include_router(graph.router)
router.include_router(rules.router)
router.include_router(validation.router)
router.include_router(guardrails.router)
router.include_router(plans.router)
router.include_router(agent_factory.router)
router.include_router(orchestrator.router)
