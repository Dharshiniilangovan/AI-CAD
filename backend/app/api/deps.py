from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi import Header, HTTPException
from sqlalchemy.orm import Session

from app.audit.actor import Actor
from app.db import get_session_factory
from app.graph import get_driver
from app.models.enums import ActorType


def get_session() -> Iterator[Session]:
    """One session per request: commit on success, roll back on any error."""
    with get_session_factory()() as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise


def get_graph_driver() -> Any:
    """The shared Neo4j driver (created on first use, no connection until a query runs)."""
    return get_driver()


def get_actor(
    x_actor: str | None = Header(default=None),
    x_actor_type: str | None = Header(default=None),
) -> Actor:
    """Who is making this request: X-Actor (name) and X-Actor-Type (user|agent|system|policy).

    The type defaults to 'user'; the name defaults to the type."""
    raw_type = (x_actor_type or "").strip() or ActorType.user.value
    try:
        actor_type = ActorType(raw_type)
    except ValueError:
        allowed = ", ".join(t.value for t in ActorType)
        raise HTTPException(
            status_code=422, detail=f"X-Actor-Type must be one of: {allowed} (got {raw_type!r})"
        ) from None
    name = (x_actor or "").strip() or actor_type.value
    if len(name) > 100:
        raise HTTPException(status_code=422, detail="X-Actor must be at most 100 characters")
    return Actor(actor_type, name)
