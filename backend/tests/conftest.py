from __future__ import annotations

import hashlib
import math
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.config import get_settings
from app.main import app
from app.models.enums import ItemKind
from app.schemas.agents import Binding, IOField, Manifest
from app.services import agent_service, embedding_service, registry_service

TEST_DB = "aicad_test"
BACKEND_DIR = Path(__file__).resolve().parents[1]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """`real_llm` tests are slow and need Ollama: they run only when asked for, either with
    `-m real_llm` or with RUN_REAL_LLM=1."""
    asked = "real_llm" in (config.getoption("markexpr") or "") or os.environ.get("RUN_REAL_LLM") == "1"
    if asked:
        return
    skip = pytest.mark.skip(reason="run with -m real_llm (or RUN_REAL_LLM=1)")
    for item in items:
        if item.get_closest_marker("real_llm"):
            item.add_marker(skip)


def fake_embed(text_: str) -> list[float]:
    """Deterministic 768-dim bag-of-words embedding: texts that share words are similar."""
    vec = [0.0] * 768
    for token in re.findall(r"[a-z0-9]+", text_.lower()):
        idx = int(hashlib.sha256(token.encode()).hexdigest(), 16) % 768
        vec[idx] += 1.0
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


@pytest.fixture(autouse=True)
def _fake_embeddings(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("real_embed"):
        return
    monkeypatch.setattr(embedding_service, "embed_text", fake_embed)


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    base = make_url(get_settings().database_url)
    test_url = base.set(database=TEST_DB)

    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": TEST_DB}
        ).scalar()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{TEST_DB}"'))
    admin.dispose()

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    url_str = test_url.render_as_string(hide_password=False).replace("%", "%%")
    cfg.set_main_option("sqlalchemy.url", url_str)
    command.upgrade(cfg, "head")

    eng = create_engine(test_url)
    wipe_audit(eng)
    yield eng
    eng.dispose()


def _vacuum_agent_versions(engine: Engine) -> None:
    """Rolled-back inserts stay in the HNSW index until vacuum. An HNSW scan returns its ef_search
    nearest entries before the WHERE filter, so hundreds of dead seeded versions would crowd the
    live ones out of capability search. Autovacuum is too slow for a test run."""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("VACUUM agent_versions"))


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    """A session inside an outer transaction that is rolled back after each test."""
    _vacuum_agent_versions(engine)
    conn = engine.connect()
    outer = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
    try:
        yield s
    finally:
        s.close()
        outer.rollback()
        conn.close()


@pytest.fixture
def client(session: Session) -> Iterator[TestClient]:
    def _override() -> Iterator[Session]:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise

    app.dependency_overrides[get_session] = _override
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_session, None)


# ------------------------------------------------------------------ helpers


def make_manifest(summary: str = "Does a thing", **kw: Any) -> Manifest:
    return Manifest(
        summary=summary,
        inputs=kw.pop("inputs", [IOField(name="in_a", type="number")]),
        outputs=kw.pop("outputs", [IOField(name="out_a", type="object")]),
        **kw,
    )


def make_published_item(
    session: Session, kind: ItemKind, name: str, spec: dict[str, Any] | None = None
) -> None:
    specs: dict[ItemKind, dict[str, Any]] = {
        ItemKind.skill: {"instructions_md": "# do it"},
        ItemKind.tool: {"kind": "http", "input_schema": {"type": "object"}, "description": "t"},
        ItemKind.mcp_server: {
            "transport": "streamable-http",
            "url": "http://x/mcp",
            "declared_tools": ["a"],
        },
    }
    item = registry_service.create_item(session, kind, name)
    registry_service.add_version(session, item, spec or specs[kind])
    registry_service.publish(session, item, 1)


def make_agent_version(
    session: Session,
    name: str = "agent_x",
    summary: str = "Does a thing",
    bindings: list[Binding] | None = None,
    prompt: str = "# prompt\nline",
):
    agent = agent_service.find_agent(session, name) or agent_service.create_agent(session, name)
    ver = agent_service.create_version(session, agent, prompt, make_manifest(summary), bindings or [])
    return agent, ver


def publish_agent_version(session: Session, agent, ver) -> None:
    from app.models.enums import AgentStatus

    agent_service.record_test_result(session, agent, ver.version, True, "ok")
    agent_service.transition(session, agent, ver.version, AgentStatus.testing)
    agent_service.transition(session, agent, ver.version, AgentStatus.published)


# --------------------------------------------------------- audit / llm helpers


def wipe_audit(engine: Engine) -> None:
    """Delete committed audit rows (append-only triggers are disabled only inside this
    transaction). Used by tests that commit, and at session start to clear crashed runs."""
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
        conn.execute(text("DELETE FROM audit_events"))
        conn.execute(text("DELETE FROM orchestrator_steps"))  # they reference orchestrator runs
        conn.execute(text("DELETE FROM orchestrator_runs"))  # they reference runs, plans, designs
        conn.execute(text("DELETE FROM agent_factory_requests"))  # they reference runs and plans
        conn.execute(text("DELETE FROM plans"))  # they reference runs and designs
        conn.execute(text("DELETE FROM runs"))
        conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))  # pending FK checks block ALTER
        conn.execute(text("ALTER TABLE audit_events ENABLE TRIGGER USER"))


@pytest.fixture
def clean_audit(engine: Engine) -> Iterator[None]:
    """For tests that COMMIT audit rows: wipe them before and after."""
    wipe_audit(engine)
    yield
    wipe_audit(engine)


def ollama_reply(
    content: str = "pong",
    thinking: str | None = None,
    prompt_eval_count: int | None = 17,
    eval_count: int | None = 5,
    total_duration_ns: int | None = 2_000_000_000,
) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if thinking is not None:
        msg["thinking"] = thinking
    data: dict[str, Any] = {"model": "x", "message": msg, "done": True}
    if prompt_eval_count is not None:
        data["prompt_eval_count"] = prompt_eval_count
    if eval_count is not None:
        data["eval_count"] = eval_count
    if total_duration_ns is not None:
        data["total_duration"] = total_duration_ns
    return data


class FakeOllama:
    """httpx handler that replays queued replies and records the JSON bodies it received."""

    def __init__(self, *replies: Any) -> None:
        import httpx

        self._httpx = httpx
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.urls: list[str] = []

    def __call__(self, request: Any) -> Any:
        import json

        self.requests.append(json.loads(request.content))
        self.urls.append(str(request.url))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, self._httpx.Response):
            return reply
        return self._httpx.Response(200, json=reply)


def make_llm(*replies: Any, **settings: Any) -> tuple[Any, FakeOllama]:
    import httpx

    from app.config import Settings
    from app.llm import LLMClient

    fake = FakeOllama(*replies)
    defaults: dict[str, Any] = dict(
        planner_model="qwen3:8b",
        worker_model="qwen3:4b",
        ollama_base_url="http://ollama.test",
        llm_max_retries=2,
        llm_temperature=0.2,
        llm_think_planner=True,
        llm_think_worker=True,
    )
    client = LLMClient(Settings(**(defaults | settings)), transport=httpx.MockTransport(fake))
    return client, fake


# ------------------------------------------------------------ designs / artifacts


class FakeStorage:
    """In-memory stand-in for the MinIO helpers in app.storage."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.content_types: dict[str, str] = {}
        self.unavailable = False

    def put(self, key: str, data: bytes) -> None:
        self.objects[key] = data

    def head_object(self, key: str, bucket: str | None = None) -> dict[str, Any]:
        self._check()
        data = self.objects.get(key)
        return {"exists": data is not None, "size": None if data is None else len(data)}

    def read_json(self, key: str, bucket: str | None = None) -> Any:
        import json

        from app import storage

        self._check()
        if key not in self.objects:
            raise storage.ObjectNotFound(key)
        return json.loads(self.objects[key])

    def open_object_stream(self, key: str, bucket: str | None = None) -> Any:
        from app import storage

        self._check()
        if key not in self.objects:
            raise storage.ObjectNotFound(key)
        data = self.objects[key]
        chunks = (data[i : i + 7] for i in range(0, len(data), 7))
        return storage.ObjectStream(chunks=chunks, size=len(data), content_type="application/octet-stream")

    def read_object(self, key: str, max_bytes: int, bucket: str | None = None) -> bytes:
        from app import storage

        self._check()
        if key not in self.objects:
            raise storage.ObjectNotFound(key)
        if len(self.objects[key]) > max_bytes:
            raise ValueError(f"{key} is larger than {max_bytes} bytes")
        return self.objects[key]

    def put_object(self, key: str, data: bytes, content_type: str, bucket: str | None = None) -> None:
        self._check()
        self.objects[key] = data
        self.content_types[key] = content_type

    def _check(self) -> None:
        if self.unavailable:
            from botocore.exceptions import EndpointConnectionError

            raise EndpointConnectionError(endpoint_url="http://minio.test")

    def make_export(
        self,
        name: str = "demo",
        *,
        design_id: Any = None,
        parent_version: int | None = None,
        run_id: Any = None,
        head_angle: float = 10.0,
    ) -> dict[str, Any]:
        """Put a STEP and an IGES object (with meta.json) in storage; return the ingest body."""
        import json
        import uuid

        artifacts = []
        contents = {
            "step": b"ISO-10303-21;\n" + uuid.uuid4().bytes * 40,
            "iges": b" " * 72 + b"S0000001\n" + uuid.uuid4().bytes * 50,
        }
        for kind, data in contents.items():
            aid = uuid.uuid4()
            filename = f"{name}.{kind}"
            sha = hashlib.sha256(data).hexdigest()
            key = f"artifacts/{aid}/{filename}"
            self.put(key, data)
            self.put(
                f"artifacts/{aid}/meta.json",
                json.dumps({"artifact_id": str(aid), "kind": kind, "sha256": sha}).encode(),
            )
            artifacts.append(
                {
                    "artifact_id": str(aid),
                    "kind": kind,
                    "filename": filename,
                    "object_key": key,
                    "sha256": sha,
                    "size_bytes": len(data),
                    "content_type": f"model/{kind}",
                }
            )
        return {
            "design_id": None if design_id is None else str(design_id),
            "design_name": name,
            "parent_version": parent_version,
            "run_id": None if run_id is None else str(run_id),
            "spec": {"neck": {"head_angle_deg": head_angle}},
            "spec_sha256": hashlib.sha256(name.encode()).hexdigest(),
            "metrics": {
                "parts": {p: {"is_valid": True} for p in ("handle_body", "end_cap", "brush_head")},
                "assembly": {"total_volume_mm3": 49912.6},
                "handle": {"min_wall_thickness_mm": 1.6},
                "cavity": {"margin_percent": 16.65},
                "head": {"head_angle_deg": head_angle},
            },
            "features": [{"name": "handle", "type": "handle"}],
            "mates": [{"a": "x", "b": "y", "kind": "insert", "clearance_mm": 0.2}],
            "roundtrip": {"step": {"ok": True, "solids": 3, "volume_error_percent": 0.0}},
            "artifacts": artifacts,
        }


@pytest.fixture
def fake_storage(monkeypatch: pytest.MonkeyPatch) -> FakeStorage:
    from app import storage

    fake = FakeStorage()
    for name in ("head_object", "read_json", "open_object_stream", "read_object", "put_object"):
        monkeypatch.setattr(storage, name, getattr(fake, name))
    return fake


@pytest.fixture
def clean_designs(engine: Engine) -> Iterator[None]:
    """For tests that COMMIT designs: remove them (and the audit rows) before and after."""

    def wipe() -> None:
        with engine.begin() as conn:
            for table in (
                "orchestrator_steps", "orchestrator_runs", "plans", "validation_results", "validation_runs",
                "artifacts", "design_versions", "designs",
            ):  # fmt: skip
                conn.execute(text(f"DELETE FROM {table}"))
        wipe_audit(engine)

    wipe()
    yield
    wipe()


# ----------------------------------------------------------------- graph / neo4j


@pytest.fixture(autouse=True)
def scheduled_builds(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, int]]:
    """Ingest schedules a graph build; by default tests only record that it did.

    Tests that want the real build (or their own stand-in) patch graph_service themselves."""
    from app.services import graph_service

    calls: list[tuple[Any, int]] = []
    monkeypatch.setattr(
        graph_service, "build_in_background", lambda design_id, version: calls.append((design_id, version))
    )
    return calls


@pytest.fixture(scope="session")
def neo4j_driver() -> Iterator[Any]:
    """The real Neo4j driver; the test is skipped, saying why, if Neo4j is unreachable."""
    from app.graph import get_driver, verify_connectivity

    driver = get_driver()
    try:
        verify_connectivity(driver)
    except Exception as exc:
        pytest.skip(f"Neo4j is unreachable at {get_settings().neo4j_uri}: {type(exc).__name__}: {exc}")
    yield driver


@pytest.fixture
def graph_ids(neo4j_driver: Any) -> Iterator[list[str]]:
    """Design ids a test put in the graph; their nodes are removed afterwards."""
    ids: list[str] = []
    yield ids
    with neo4j_driver.session() as s:
        for design_id in ids:
            s.run("MATCH (n {design_id: $id}) DETACH DELETE n", id=design_id).consume()


@pytest.fixture
def committed_client(engine: Engine) -> Iterator[TestClient]:
    """A client whose requests really commit (to the test database)."""
    from sqlalchemy.orm import sessionmaker

    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override() -> Iterator[Session]:
        with factory() as s:
            try:
                yield s
                s.commit()
            except Exception:
                s.rollback()
                raise

    app.dependency_overrides[get_session] = override
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_session, None)
