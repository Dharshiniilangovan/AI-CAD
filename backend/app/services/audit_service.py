from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import desc, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.audit.actor import SYSTEM, Actor
from app.audit.hashing import GENESIS_HASH, clean_text, compute_hash, event_payload, normalize
from app.models.audit import AuditEvent, Run
from app.models.base import utcnow
from app.models.enums import EventStatus
from app.services.errors import Invalid, NotFound, Unavailable

__all__ = [
    "Actor",
    "SYSTEM",
    "SpanHandle",
    "build_trace",
    "get_event",
    "list_events",
    "record",
    "record_committed",
    "span",
    "verify_chain",
]

logger = logging.getLogger(__name__)

# Serialises all audit writers so the chain has exactly one tail ("AUDIT_CH" as a bigint).
AUDIT_LOCK_KEY = 0x41554449545F4348
DEFAULT_LOCK_TIMEOUT_MS = 10_000


def _insert(
    session: Session,
    event_type: str,
    actor: Actor,
    *,
    run_id: uuid.UUID | None,
    parent_event_id: uuid.UUID | None,
    subject_type: str | None,
    subject_id: str | None,
    status: EventStatus | str,
    inputs: Any,
    reasoning: str | None,
    output: Any,
    metadata: Any,
    event_id: uuid.UUID | None,
) -> AuditEvent:
    if not event_type or not event_type.strip():
        raise Invalid("event_type must not be empty")
    status = EventStatus(status)
    if run_id is not None and session.get(Run, run_id) is None:
        raise NotFound(f"Run {run_id} not found")

    # Serialise writers; the lock is held until this transaction ends. Read the tail inside it.
    session.execute(select(func.pg_advisory_xact_lock(AUDIT_LOCK_KEY)))
    prev_hash = session.scalar(select(AuditEvent.hash).order_by(desc(AuditEvent.seq)).limit(1))
    prev_hash = prev_hash or GENESIS_HASH

    ev_id = event_id or uuid.uuid4()
    ts = utcnow()
    payload = event_payload(
        id=ev_id,
        ts=ts,
        run_id=run_id,
        parent_event_id=parent_event_id,
        actor_type=actor.type,
        actor_name=actor.name,
        event_type=event_type,
        subject_type=subject_type,
        subject_id=subject_id,
        status=status,
        inputs=inputs,
        reasoning=reasoning,
        output=output,
        metadata=metadata,
    )
    event = AuditEvent(
        id=ev_id,
        ts=ts,
        run_id=run_id,
        parent_event_id=parent_event_id,
        actor_type=actor.type,
        actor_name=payload["actor_name"],
        event_type=payload["event_type"],
        subject_type=payload["subject_type"],
        subject_id=payload["subject_id"],
        status=status,
        inputs=payload["inputs"],
        reasoning=payload["reasoning"],
        output=payload["output"],
        event_metadata=payload["metadata"],
        prev_hash=prev_hash,
        hash=compute_hash(prev_hash, payload),
    )
    session.add(event)
    session.flush()
    return event


def record(
    session: Session,
    event_type: str,
    actor: Actor = SYSTEM,
    *,
    run_id: uuid.UUID | None = None,
    parent_event_id: uuid.UUID | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    status: EventStatus | str = EventStatus.ok,
    inputs: Any = None,
    reasoning: str | None = None,
    output: Any = None,
    metadata: Any = None,
    event_id: uuid.UUID | None = None,
) -> AuditEvent:
    """Append an event in the caller's transaction.

    Takes a transaction-scoped advisory lock, so the lock is held until the caller commits
    or rolls back. Long-running callers should use `record_committed` instead."""
    return _insert(
        session,
        event_type,
        actor,
        run_id=run_id,
        parent_event_id=parent_event_id,
        subject_type=subject_type,
        subject_id=subject_id,
        status=status,
        inputs=inputs,
        reasoning=reasoning,
        output=output,
        metadata=metadata,
        event_id=event_id,
    )


def record_committed(
    event_type: str,
    actor: Actor = SYSTEM,
    *,
    run_id: uuid.UUID | None = None,
    parent_event_id: uuid.UUID | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    status: EventStatus | str = EventStatus.ok,
    inputs: Any = None,
    reasoning: str | None = None,
    output: Any = None,
    metadata: Any = None,
    event_id: uuid.UUID | None = None,
    session_factory: sessionmaker[Session] | None = None,
    lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
) -> AuditEvent:
    """Append an event in its own short-lived transaction: take the advisory lock, insert,
    commit, close. The event is durable and visible to other connections on return, and the
    lock is never held while the caller does slow work.

    Must NOT be called from a transaction that already holds the audit lock (i.e. one that
    has called `record`): the two transactions would wait on each other. That case fails
    with `Unavailable` after `lock_timeout_ms` instead of hanging forever."""
    if session_factory is None:
        from app.db import get_session_factory  # lazy: no engine at import time

        session_factory = get_session_factory()
    with session_factory() as session:
        try:
            session.execute(text(f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}"))
            event = _insert(
                session,
                event_type,
                actor,
                run_id=run_id,
                parent_event_id=parent_event_id,
                subject_type=subject_type,
                subject_id=subject_id,
                status=status,
                inputs=inputs,
                reasoning=reasoning,
                output=output,
                metadata=metadata,
                event_id=event_id,
            )
            session.commit()
        except OperationalError as exc:
            session.rollback()
            if getattr(exc.orig, "sqlstate", None) == "55P03":  # lock_not_available
                raise Unavailable(
                    f"Could not take the audit lock within {lock_timeout_ms} ms. Another "
                    f"transaction holds it (possibly the caller's own, if it already "
                    f"called record()); use record() inside that transaction instead"
                ) from exc
            raise
        except Exception:
            session.rollback()
            raise
        session.refresh(event)
        session.expunge(event)
        return event


# ------------------------------------------------------------------- span


@dataclass
class SpanHandle:
    """Mutable view of the event a `span` will write on exit."""

    id: uuid.UUID
    inputs: Any = None
    output: Any = None
    reasoning: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    status: EventStatus | str = EventStatus.ok


@contextmanager
def span(
    session: Session,
    event_type: str,
    actor: Actor = SYSTEM,
    *,
    run_id: uuid.UUID | None = None,
    parent_event_id: uuid.UUID | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    inputs: Any = None,
) -> Iterator[SpanHandle]:
    """Record ONE event when the block exits, with `duration_ms` in its metadata.

    `handle.id` is known up-front, so events recorded inside the block can use it as their
    parent_event_id (the parent FK is deferred). If the block raises, the event is recorded
    with status `error` (exception message in the output) and the exception propagates."""
    handle = SpanHandle(id=uuid.uuid4(), inputs=inputs)
    start = time.perf_counter()

    def _write(status: EventStatus | str, output: Any) -> None:
        meta = {**handle.metadata, "duration_ms": round((time.perf_counter() - start) * 1000, 1)}
        record(
            session,
            event_type,
            actor,
            run_id=run_id,
            parent_event_id=parent_event_id,
            subject_type=subject_type,
            subject_id=subject_id,
            status=status,
            inputs=handle.inputs,
            reasoning=handle.reasoning,
            output=output,
            metadata=meta,
            event_id=handle.id,
        )

    try:
        yield handle
    except Exception as exc:
        try:
            _write(EventStatus.error, {"error": str(exc), "error_type": type(exc).__name__})
        except Exception:  # e.g. the body left the transaction aborted
            logger.warning("Could not record error span %s", event_type, exc_info=True)
        raise
    else:
        _write(handle.status, handle.output)


# ----------------------------------------------------------------- verify


def verify_chain(session: Session) -> dict[str, Any]:
    """Recompute every hash from the values stored in Postgres, in seq order.

    Returns {"ok", "checked", "first_bad_seq", "reason"}; `checked` is the number of events
    verified before stopping. Detects edits and removals in the middle of the chain; removal
    of the newest events cannot be detected without an external anchor."""
    t = AuditEvent.__table__.c
    rows = session.execute(
        select(
            t.seq, t.id, t.ts, t.run_id, t.parent_event_id, t.actor_type, t.actor_name,
            t.event_type, t.subject_type, t.subject_id, t.status, t.inputs, t.reasoning,
            t.output, t.metadata, t.prev_hash, t.hash,
        )
        .order_by(t.seq)
        .execution_options(yield_per=1000)
    )
    prev = GENESIS_HASH
    checked = 0
    for r in rows:
        if r.prev_hash != prev:
            reason = (
                "first event's prev_hash is not the genesis value"
                if checked == 0
                else "prev_hash does not match the previous event's hash "
                "(an event was removed, inserted or reordered)"
            )
            return {"ok": False, "checked": checked, "first_bad_seq": r.seq, "reason": reason}
        payload = event_payload(
            id=r.id, ts=r.ts, run_id=r.run_id, parent_event_id=r.parent_event_id,
            actor_type=r.actor_type, actor_name=r.actor_name, event_type=r.event_type,
            subject_type=r.subject_type, subject_id=r.subject_id, status=r.status,
            inputs=r.inputs, reasoning=r.reasoning, output=r.output, metadata=r.metadata,
        )
        if compute_hash(r.prev_hash, payload) != r.hash:
            return {
                "ok": False,
                "checked": checked,
                "first_bad_seq": r.seq,
                "reason": "hash mismatch (event content or hash was altered)",
            }
        prev = r.hash
        checked += 1
    return {"ok": True, "checked": checked, "first_bad_seq": None, "reason": None}


# ------------------------------------------------------------------ query


def list_events(
    session: Session,
    *,
    run_id: uuid.UUID | None = None,
    event_type: str | None = None,
    actor_name: str | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    status: EventStatus | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[AuditEvent]:
    q = select(AuditEvent).order_by(AuditEvent.seq)
    if run_id is not None:
        q = q.where(AuditEvent.run_id == run_id)
    if event_type is not None:
        q = q.where(AuditEvent.event_type == event_type)
    if actor_name is not None:
        q = q.where(AuditEvent.actor_name == clean_text(actor_name))
    if subject_type is not None:
        q = q.where(AuditEvent.subject_type == subject_type)
    if subject_id is not None:
        q = q.where(AuditEvent.subject_id == subject_id)
    if status is not None:
        q = q.where(AuditEvent.status == status)
    return list(session.scalars(q.limit(limit).offset(offset)))


def get_event(session: Session, event_id: uuid.UUID) -> AuditEvent:
    ev = session.scalar(select(AuditEvent).where(AuditEvent.id == event_id))
    if ev is None:
        raise NotFound(f"Audit event {event_id} not found")
    return ev


def _node(ev: AuditEvent) -> dict[str, Any]:
    return {
        "id": ev.id,
        "seq": ev.seq,
        "ts": ev.ts,
        "actor": {"type": ev.actor_type, "name": ev.actor_name},
        "event_type": ev.event_type,
        "status": ev.status,
        "inputs": ev.inputs,
        "reasoning": ev.reasoning,
        "output": ev.output,
        "metadata": ev.event_metadata,
        "children": [],
    }


def build_trace(events: Sequence[AuditEvent]) -> list[dict[str, Any]]:
    """Nest events by parent_event_id. Events whose parent is absent become roots."""
    ordered = sorted(events, key=lambda e: e.seq)
    nodes = {e.id: _node(e) for e in ordered}
    roots: list[dict[str, Any]] = []
    for e in ordered:
        parent = nodes.get(e.parent_event_id) if e.parent_event_id else None
        (parent["children"] if parent is not None else roots).append(nodes[e.id])
    return roots
