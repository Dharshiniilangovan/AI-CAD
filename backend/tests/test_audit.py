from __future__ import annotations

import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.audit.actor import SYSTEM, Actor
from app.audit.hashing import GENESIS_HASH, canonical_json, normalize
from app.models.audit import AuditEvent
from app.models.enums import ActorType, EventStatus
from app.services import audit_service as svc
from app.services.errors import Invalid, NotFound, Unavailable


def _rec(session: Session, n: int = 1, **kw) -> list[AuditEvent]:
    return [svc.record(session, "test.event", SYSTEM, inputs={"n": i}, **kw) for i in range(n)]


# ------------------------------------------------------------ append-only


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE audit_events SET status = 'ok'",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
    ],
)
def test_update_delete_truncate_are_blocked(session: Session, sql: str) -> None:
    _rec(session, 2)
    # Postgres refuses TRUNCATE while deferred-FK checks are pending in this transaction,
    # before our trigger gets to run; flush them so the append-only trigger is what fires.
    session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    with pytest.raises(DBAPIError, match="audit_events is append-only"):
        with session.begin_nested():
            session.execute(text(sql))
    assert session.scalar(text("SELECT count(*) FROM audit_events")) == 2


def test_orm_guard_blocks_update_and_delete(session: Session) -> None:
    (ev,) = _rec(session)
    ev.actor_name = "mallory"
    with pytest.raises(RuntimeError, match="append-only"):
        session.flush()
    session.expire_all()
    session.rollback()  # discard the failed flush state

    (ev,) = _rec(session)
    session.delete(ev)
    with pytest.raises(RuntimeError, match="append-only"):
        session.flush()


def test_no_application_code_updates_or_deletes_audit_events() -> None:
    pattern = re.compile(
        r"(update|delete)\(\s*AuditEvent|UPDATE\s+audit_events|DELETE\s+FROM\s+audit_events|"
        r"TRUNCATE\s+(TABLE\s+)?audit_events",
        re.IGNORECASE,
    )
    app_dir = Path(__file__).resolve().parents[1] / "app"
    offenders = [str(p) for p in app_dir.rglob("*.py") if pattern.search(p.read_text())]
    assert offenders == []


# ------------------------------------------------------------- hash chain


def test_chain_verifies_after_many_inserts(session: Session) -> None:
    evs = _rec(session, 25)
    assert evs[0].prev_hash == GENESIS_HASH
    for a, b in zip(evs, evs[1:]):
        assert b.prev_hash == a.hash
    assert [e.seq for e in evs] == sorted(e.seq for e in evs)
    assert svc.verify_chain(session) == {
        "ok": True, "checked": 25, "first_bad_seq": None, "reason": None,
    }


def test_empty_chain_is_ok(session: Session) -> None:
    assert svc.verify_chain(session) == {"ok": True, "checked": 0, "first_bad_seq": None, "reason": None}


def _disable_triggers(session: Session) -> None:
    # Pending deferred-FK checks block ALTER TABLE, so flush them first. The DDL is
    # transactional: it is undone when the test's transaction rolls back.
    session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    session.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))


@pytest.mark.parametrize(
    "set_clause",
    [
        "actor_name = 'mallory'",
        "status = 'blocked'",
        "reasoning = 'forged'",
        "output = '{\"forged\": true}'::jsonb",
        "inputs = '{\"n\": 999}'::jsonb",
        "metadata = '{\"x\": 1}'::jsonb",
        "event_type = 'other.type'",
        "subject_id = 'forged'",
        "ts = ts + interval '1 microsecond'",
        "hash = repeat('a', 64)",
    ],
)
def test_tamper_detection_reports_first_bad_seq(session: Session, set_clause: str) -> None:
    evs = _rec(session, 6)
    target = evs[3]
    _disable_triggers(session)
    session.execute(text(f"UPDATE audit_events SET {set_clause} WHERE seq = :s"), {"s": target.seq})
    res = svc.verify_chain(session)
    assert res["ok"] is False and res["first_bad_seq"] == target.seq
    assert res["checked"] == 3 and "hash mismatch" in res["reason"]


def test_tamper_prev_hash_detected(session: Session) -> None:
    evs = _rec(session, 5)
    _disable_triggers(session)
    session.execute(
        text("UPDATE audit_events SET prev_hash = repeat('b', 64) WHERE seq = :s"), {"s": evs[2].seq}
    )
    res = svc.verify_chain(session)
    assert res["first_bad_seq"] == evs[2].seq and "prev_hash" in res["reason"]


def test_deleted_middle_event_detected_at_the_next_one(session: Session) -> None:
    evs = _rec(session, 5)
    _disable_triggers(session)
    session.execute(text("DELETE FROM audit_events WHERE seq = :s"), {"s": evs[2].seq})
    res = svc.verify_chain(session)
    assert res["ok"] is False and res["first_bad_seq"] == evs[3].seq
    assert "removed" in res["reason"]


def test_first_event_must_have_genesis_prev_hash(session: Session) -> None:
    evs = _rec(session, 2)
    _disable_triggers(session)
    session.execute(text("DELETE FROM audit_events WHERE seq = :s"), {"s": evs[0].seq})
    res = svc.verify_chain(session)
    assert res["first_bad_seq"] == evs[1].seq and "genesis" in res["reason"]


# ------------------------------------------------------------ JSONB round trip

PAYLOADS = {
    "unicode": {"text": "héllo ✓ 日本語 😀 \u202e", "ключ": "значение"},
    "nested": {"a": {"b": [1, 2, {"c": [None, True, False, "x"]}]}, "empty": {}, "e2": []},
    "floats": {"a": 0.1, "b": 1.5e-7, "c": 3.141592653589793, "d": -2.5, "e": 1e15, "f": 123456789.123456789},
    "ints": {"small": 0, "neg": -7, "big": 2**63 + 5, "huge": 2**100},
    "integral_floats": {"a": 1.0, "b": 100.0, "c": 1e16, "d": 1e22, "e": 1.5e20, "f": 1e23, "g": 1e300},
    "negative_zero": {"z": -0.0},
    "non_finite": {"nan": float("nan"), "inf": float("inf"), "ninf": float("-inf")},
    "nul_chars": {"s": "a\x00b", "k\x00": "v"},
    "scalars": 42,
    "string": "just a string",
    "list": [1, "two", 3.0, None],
    "null_nested": {"a": None},
    "non_str_keys": {1: "one", 2.5: "x"},
    "objects": {"id": uuid.UUID(int=7), "when": datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=timezone.utc),
                "tier": ActorType.agent, "tuple": (1, 2)},
}


@pytest.mark.parametrize("name", list(PAYLOADS))
def test_jsonb_round_trip_keeps_hash_verifiable(session: Session, name: str) -> None:
    payload = PAYLOADS[name]
    ev = svc.record(
        session, "rt", SYSTEM, inputs=payload, output=payload, metadata=payload,
        reasoning="reasoning ✓ \x00 nul",
    )
    seq = ev.seq
    session.expire_all()  # force a re-read from Postgres
    stored = session.scalar(select(AuditEvent).where(AuditEvent.seq == seq))
    assert stored.inputs == normalize(payload)
    assert stored.output == normalize(payload) and stored.event_metadata == normalize(payload)
    assert stored.reasoning == "reasoning ✓ \\u0000 nul"
    assert svc.verify_chain(session)["ok"], name


def test_jsonb_round_trip_value_specifics(session: Session) -> None:
    ev = svc.record(session, "rt", SYSTEM, inputs=PAYLOADS["integral_floats"] | PAYLOADS["ints"])
    session.expire_all()
    got = session.scalar(select(AuditEvent.inputs).where(AuditEvent.seq == ev.seq))
    assert got["a"] == 1.0 and isinstance(got["a"], float)  # 1.0 stays a float
    assert got["d"] == 10**22 and isinstance(got["d"], int)  # 1e22 -> int, as Postgres returns it
    assert got["f"] == 10**23 and got["g"] == 10**300
    assert got["huge"] == 2**100 and got["big"] == 2**63 + 5


def test_none_payloads_are_sql_null(session: Session) -> None:
    ev = svc.record(session, "rt", SYSTEM)
    session.expire_all()
    row = session.execute(
        text("SELECT inputs IS NULL, output IS NULL, metadata IS NULL, reasoning IS NULL "
             "FROM audit_events WHERE seq = :s"), {"s": ev.seq}
    ).one()
    assert tuple(row) == (True, True, True, True)
    assert svc.verify_chain(session)["ok"]


def test_canonical_json_is_order_independent_and_compact() -> None:
    assert canonical_json({"b": 1, "a": [1, {"z": 1, "y": 2}]}) == '{"a":[1,{"y":2,"z":1}],"b":1}'
    assert canonical_json({"é": "日"}) == '{"é":"日"}'  # ensure_ascii=False


@pytest.mark.parametrize("micro", [0, 1, 123456, 999999])
def test_timestamp_microseconds_round_trip(
    session: Session, monkeypatch: pytest.MonkeyPatch, micro: int
) -> None:
    fixed = datetime(2026, 3, 4, 5, 6, 7, micro, tzinfo=timezone.utc)
    monkeypatch.setattr(svc, "utcnow", lambda: fixed)
    svc.record(session, "ts.test", SYSTEM)
    assert svc.verify_chain(session)["ok"]


def test_verification_is_independent_of_session_timezone(session: Session) -> None:
    _rec(session, 3)
    session.execute(text("SET LOCAL TIME ZONE 'Asia/Kolkata'"))
    assert svc.verify_chain(session)["ok"]


# --------------------------------------------------------------------- record


def test_record_validates_and_normalises(session: Session) -> None:
    with pytest.raises(Invalid):
        svc.record(session, "  ", SYSTEM)
    with pytest.raises(NotFound, match="Run"):
        svc.record(session, "x", SYSTEM, run_id=uuid.uuid4())
    ev = svc.record(session, "x", Actor.agent("dfm_agent", 2), status="flagged")
    assert ev.actor_type == ActorType.agent and ev.actor_name == "dfm_agent@v2"
    assert ev.status == EventStatus.flagged
    with pytest.raises(ValueError):
        svc.record(session, "x", SYSTEM, status="bogus")


# ----------------------------------------------------------------------- span


def test_span_records_one_event_with_duration(session: Session) -> None:
    with svc.span(session, "work.done", SYSTEM, inputs={"q": 1}, subject_type="t", subject_id="1") as sp:
        sp.output = {"result": 42}
        sp.reasoning = "because"
        sp.metadata["extra"] = "yes"
    (e,) = svc.list_events(session, event_type="work.done")
    assert e.id == sp.id and e.status == EventStatus.ok
    assert e.inputs == {"q": 1} and e.output == {"result": 42} and e.reasoning == "because"
    assert e.event_metadata["extra"] == "yes" and e.event_metadata["duration_ms"] >= 0


def test_span_records_error_and_reraises(session: Session) -> None:
    with pytest.raises(ValueError, match="boom"):
        with svc.span(session, "work.fail", SYSTEM) as sp:
            sp.metadata["k"] = "v"
            raise ValueError("boom")
    (e,) = svc.list_events(session, event_type="work.fail")
    assert e.status == EventStatus.error
    assert e.output == {"error": "boom", "error_type": "ValueError"}
    assert e.event_metadata["k"] == "v" and "duration_ms" in e.event_metadata


def test_span_can_flag_status(session: Session) -> None:
    with svc.span(session, "work.flag", SYSTEM) as sp:
        sp.status = "flagged"
    assert svc.list_events(session, event_type="work.flag")[0].status == EventStatus.flagged


# ---------------------------------------------------------------- trace/query


def test_trace_tree_nesting(session: Session) -> None:
    from app.services import run_service

    run = run_service.create_run(session, "trace me")
    root = svc.list_events(session, run_id=run.id)[0]
    a = svc.record(session, "step.a", SYSTEM, run_id=run.id, parent_event_id=root.id)
    b = svc.record(session, "step.b", SYSTEM, run_id=run.id, parent_event_id=root.id)
    a1 = svc.record(session, "step.a1", SYSTEM, run_id=run.id, parent_event_id=a.id)
    events = svc.list_events(session, run_id=run.id)
    roots = svc.build_trace(events)
    assert [r["event_type"] for r in roots] == ["run.created"]
    kids = roots[0]["children"]
    assert [k["event_type"] for k in kids] == ["step.a", "step.b"]
    assert [c["event_type"] for c in kids[0]["children"]] == ["step.a1"]
    assert kids[1]["children"] == []
    node = roots[0]
    assert set(node) >= {"id", "seq", "ts", "actor", "event_type", "status", "inputs",
                         "reasoning", "output", "metadata", "children"}
    assert node["actor"] == {"type": ActorType.system, "name": "system"}
    assert b.id == kids[1]["id"] and a1.parent_event_id == a.id


def test_trace_events_with_parent_outside_the_set_become_roots(session: Session) -> None:
    from app.services import run_service

    run = run_service.create_run(session, "x")
    first = svc.list_events(session, run_id=run.id)[0]
    svc.record(session, "child", SYSTEM, run_id=run.id, parent_event_id=first.id)
    only_child = [e for e in svc.list_events(session, run_id=run.id) if e.event_type == "child"]
    assert [r["event_type"] for r in svc.build_trace(only_child)] == ["child"]


def test_list_events_filters_and_paging(session: Session) -> None:
    from app.services import run_service

    r1, r2 = run_service.create_run(session, "one"), run_service.create_run(session, "two")
    svc.record(session, "a.x", Actor.user("ann"), run_id=r1.id, subject_type="doc", subject_id="1")
    svc.record(session, "a.y", Actor.user("bob"), run_id=r1.id, subject_type="doc", subject_id="2", status="error")
    svc.record(session, "a.x", Actor.agent("ag", 1), run_id=r2.id, subject_type="item", subject_id="1")

    def types(**kw):
        return [e.event_type for e in svc.list_events(session, **kw)]

    assert types(run_id=r1.id) == ["run.created", "a.x", "a.y"]
    assert types(run_id=r2.id) == ["run.created", "a.x"]
    assert types(event_type="a.x") == ["a.x", "a.x"]
    assert types(actor_name="bob") == ["a.y"]
    assert types(actor_name="ag@v1") == ["a.x"]
    assert types(subject_type="doc") == ["a.x", "a.y"]
    assert types(subject_type="doc", subject_id="2") == ["a.y"]
    assert types(status=EventStatus.error) == ["a.y"]
    assert types(event_type="a.x", subject_type="item") == ["a.x"]
    all_seqs = [e.seq for e in svc.list_events(session)]
    assert all_seqs == sorted(all_seqs)
    assert [e.seq for e in svc.list_events(session, limit=2, offset=1)] == all_seqs[1:3]
    with pytest.raises(NotFound):
        svc.get_event(session, uuid.uuid4())


# ------------------------------------------- committed transactions (real DB)


def test_concurrent_writers_keep_a_valid_chain(engine: Engine, clean_audit: None) -> None:
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    per_thread, errors = 25, []
    barrier = threading.Barrier(2)

    def worker(name: str) -> None:
        try:
            barrier.wait()
            for i in range(per_thread):
                with factory() as s:
                    svc.record(s, "concurrent", Actor.user(name), inputs={"i": i})
                    s.commit()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("t1", "t2")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []

    with factory() as s:
        res = svc.verify_chain(s)
        assert res == {"ok": True, "checked": 2 * per_thread, "first_bad_seq": None, "reason": None}
        rows = s.execute(select(AuditEvent.seq, AuditEvent.prev_hash, AuditEvent.hash).order_by(AuditEvent.seq)).all()
        assert len({r.prev_hash for r in rows}) == len(rows)  # linear: no fork
        # both threads interleaved
        assert {e.actor_name for e in svc.list_events(s, limit=500)} == {"t1", "t2"}


def test_record_committed_is_visible_to_other_connections_immediately(
    engine: Engine, clean_audit: None
) -> None:
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    caller = Session(bind=engine)
    try:
        caller.execute(text("SELECT 1"))  # the caller's transaction is open...
        assert caller.in_transaction()

        ev = svc.record_committed(
            "committed.event", Actor.user("zed"), inputs={"k": "v"}, session_factory=factory
        )
        assert ev.seq is not None and ev.hash

        # ...and the event is already visible from a different, brand-new connection.
        with engine.connect() as other:
            row = other.execute(
                text("SELECT event_type, actor_name, hash FROM audit_events WHERE id = :i"),
                {"i": ev.id},
            ).one()
        assert tuple(row) == ("committed.event", "zed", ev.hash)
        assert caller.in_transaction()  # still open, untouched
    finally:
        caller.rollback()
        caller.close()
    # chain stays valid, and the event survives the caller's rollback
    with factory() as s:
        assert svc.verify_chain(s)["checked"] == 1 and svc.verify_chain(s)["ok"]


def test_record_committed_chains_with_regular_records(engine: Engine, clean_audit: None) -> None:
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        svc.record(s, "first", SYSTEM)
        s.commit()
    e2 = svc.record_committed("second", SYSTEM, session_factory=factory)
    with factory() as s:
        svc.record(s, "third", SYSTEM)
        s.commit()
        assert svc.verify_chain(s) == {"ok": True, "checked": 3, "first_bad_seq": None, "reason": None}
    assert e2.prev_hash != GENESIS_HASH


def test_record_committed_fails_fast_instead_of_deadlocking(engine: Engine, clean_audit: None) -> None:
    """If the caller's own open transaction already holds the audit lock, wait then fail."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    caller = Session(bind=engine)
    try:
        svc.record(caller, "holds.lock", SYSTEM)  # uncommitted: lock is held
        with pytest.raises(Unavailable, match="audit lock"):
            svc.record_committed("blocked", SYSTEM, session_factory=factory, lock_timeout_ms=300)
    finally:
        caller.rollback()
        caller.close()


def test_span_children_may_reference_the_span_before_it_is_written(
    engine: Engine, clean_audit: None
) -> None:
    """The parent FK is deferred: children are written first, the span row last."""
    with Session(bind=engine) as s:
        with svc.span(s, "orchestration", SYSTEM) as sp:
            svc.record(s, "child.1", SYSTEM, parent_event_id=sp.id)
            svc.record(s, "child.2", SYSTEM, parent_event_id=sp.id)
        s.commit()  # succeeds: the span row exists by commit time
        events = svc.list_events(s)
        tree = svc.build_trace(events)
        assert [r["event_type"] for r in tree] == ["orchestration"]
        assert [c["event_type"] for c in tree[0]["children"]] == ["child.1", "child.2"]
        assert svc.verify_chain(s)["ok"]


def test_dangling_parent_is_rejected_at_commit(engine: Engine, clean_audit: None) -> None:
    with Session(bind=engine) as s:
        svc.record(s, "orphan", SYSTEM, parent_event_id=uuid.uuid4())
        with pytest.raises(IntegrityError, match="fk_audit_events_parent_event_id"):
            s.commit()


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE audit_events SET status = 'ok' WHERE seq = (SELECT min(seq) FROM audit_events)",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
    ],
)
def test_committed_rows_are_protected_from_standalone_statements(
    engine: Engine, clean_audit: None, sql: str
) -> None:
    """Same as running the statement from psql: autocommit, data already committed."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        svc.record(s, "protected", SYSTEM)
        s.commit()
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        with pytest.raises(DBAPIError, match="audit_events is append-only"):
            conn.execute(text(sql))
        assert conn.execute(text("SELECT count(*) FROM audit_events")).scalar() == 1
