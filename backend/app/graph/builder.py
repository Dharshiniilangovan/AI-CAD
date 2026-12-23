"""Turns one design version into graph rows (pure), and writes them to Neo4j.

`build_payload` takes plain data (no ORM objects, no driver) and returns a GraphPayload, so the
mapping is unit-testable. `write_design_graph` is the only function that talks to Neo4j: ONE
write transaction per version, every value passed as a query parameter."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app.graph.diff import DESIGN_METRIC_KEYS
from app.graph.schema import (
    AGENT_RUN,
    ARTIFACT,
    DERIVED_FROM,
    DESIGN,
    FEATURE,
    HAS_ARTIFACT,
    HAS_FEATURE,
    HAS_PARAMETER,
    MATES_WITH,
    NODE_LABELS,
    PARAMETER,
    PRODUCED_BY,
    UNIQUE_PROPERTY,
    VALIDATED_BY,
    VALIDATION_RESULT,
    ensure_schema_once,
)

Scalar = bool | int | float | str


class GraphBuildError(ValueError):
    """The stored data cannot be turned into a graph (the message says why)."""


# ---------------------------------------------------------------- mapping tables

# Mate endpoints name a part and a sub-part ("handle_body.cavity_opening"), not a feature.
# These are the endpoints cad_mcp/graph.py emits, and the feature each one stands for.
MATE_ENDPOINT_ALIASES = {
    "brush_head.stem": "brush_head",
    "handle_body.socket": "socket",
    "end_cap.spigot": "end_cap",
    "handle_body.cavity_opening": "cavity",
    "end_cap.o_ring_groove": "end_cap_o_ring_groove",
    "handle_body.shaft_seal_groove": "coupling_shaft_seal_groove",
}

# A feature's parameters have bare names ("length_mm"). Which spec leaf each one is, per feature
# type: (spec section its names live in, {parameter: full spec path} for the exceptions).
FEATURE_PARAMETER_SOURCES: dict[str, tuple[str | None, dict[str, str]]] = {
    "handle": ("handle", {}),
    "neck": ("neck", {}),
    "boss": ("neck", {}),
    "socket": ("head_coupling", {}),
    "cavity": ("cavity", {}),
    "end_cap": (None, {"length_mm": "handle.end_cap_length_mm"}),
    "brush_head": ("brush_head", {"stem_diameter_mm": "head_coupling.stem_diameter_mm"}),
    "seal_groove": ("seal", {}),
}

LOCAL_PARAMETER_PREFIX = "features"


# --------------------------------------------------------------------- inputs


@dataclass(frozen=True)
class ArtifactSource:
    artifact_id: str
    kind: str
    filename: str
    sha256: str
    size_bytes: int
    object_key: str


@dataclass(frozen=True)
class AgentRunSource:
    event_id: str
    actor_type: str
    actor_name: str
    run_id: str | None
    ts: str
    event_type: str


@dataclass(frozen=True)
class ValidationSource:
    """One stored rule result of one validation run."""

    validation_run_id: str
    gate: str
    rule: str
    status: str
    measured_value: Any
    threshold: Any
    message: str
    audit_event_id: str | None
    created_at: str


@dataclass(frozen=True)
class DesignSource:
    design_id: str
    version: int
    name: str
    parent_version: int | None
    spec_sha256: str
    created_by: str | None
    created_at: str
    spec: dict[str, Any]
    key_metrics: dict[str, Any]
    features: list[dict[str, Any]]
    mates: list[dict[str, Any]]
    artifacts: list[ArtifactSource]
    agent_run: AgentRunSource | None = None
    validation_results: list[ValidationSource] = field(default_factory=list)


@dataclass(frozen=True)
class GraphPayload:
    key: str
    parent_key: str | None
    design: dict[str, Any]
    features: list[dict[str, Any]]  # {"key", "props"}
    parameters: list[dict[str, Any]]  # {"key", "props"}
    design_parameter_keys: list[str]
    feature_parameters: list[dict[str, str]]  # {"feature", "parameter"}
    mates: list[dict[str, Any]]  # {"a", "b", "kind", "clearance_mm"}
    artifacts: list[dict[str, Any]]  # {"artifact_id", "props"}
    agent_run: dict[str, Any] | None
    validation_results: list[dict[str, Any]] = field(default_factory=list)  # {"key", "props"}

    def expected_counts(self) -> dict[str, int]:
        """Nodes and relationships this payload creates (not DERIVED_FROM, which depends on what
        else is in the graph)."""
        nodes = 1 + len(self.features) + len(self.parameters) + len(self.artifacts)
        nodes += len(self.validation_results)
        rels = (
            len(self.features)  # HAS_FEATURE
            + len(self.mates)
            + len(self.feature_parameters)
            + len(self.design_parameter_keys)
            + len(self.artifacts)  # HAS_ARTIFACT
            + len(self.validation_results)  # VALIDATED_BY
        )
        if self.agent_run is not None:
            nodes += 1
            rels += 1 + len(self.artifacts)  # PRODUCED_BY from the design and each artifact
        return {"nodes": nodes, "relationships": rels}


# ------------------------------------------------------------------- key helpers


def design_key(design_id: str, version: int) -> str:
    return f"{design_id}:{version}"


def feature_key(design_id: str, version: int, name: str) -> str:
    return f"{design_id}:{version}:{name}"


def parameter_key(design_id: str, version: int, path: str) -> str:
    return f"{design_id}:{version}:{path}"


def validation_key(design_id: str, version: int, validation_run_id: str, rule: str) -> str:
    """Unique because a rule id occurs once per validation run."""
    return f"{design_id}:{version}:{validation_run_id}:{rule}"


def validation_props(design_id: str, version: int, v: ValidationSource) -> dict[str, Any]:
    measured = v.measured_value
    numeric = isinstance(measured, (int, float)) and not isinstance(measured, bool)
    return {
        "key": validation_key(design_id, version, v.validation_run_id, v.rule),
        "design_id": design_id,
        "version": version,
        "validation_run_id": v.validation_run_id,
        "gate": v.gate,
        "rule": v.rule,
        "status": v.status,
        # Numbers only, so the property has one type; a yes/no measurement is in the message.
        "measured_value": measured if numeric else None,
        "threshold_json": json.dumps(v.threshold, sort_keys=True),
        "message": v.message,
        "audit_event_id": v.audit_event_id,
        "created_at": v.created_at,
    }


# ------------------------------------------------------------------- flattening


def is_scalar(value: Any) -> bool:
    return isinstance(value, (bool, int, float, str))


def scalar_leaves(data: Any, prefix: str = "") -> dict[str, Scalar]:
    """{dotted.path: value} for the numeric/bool/string leaves of nested dicts.

    Lists and nulls are skipped: they cannot be a Neo4j property value of a single type."""
    found: dict[str, Scalar] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, dict):
                found.update(scalar_leaves(value, path))
            elif is_scalar(value):
                found[path] = value
    return found


def flat_properties(prefix: str, data: Any) -> dict[str, Scalar]:
    """`p_<param>` / `m_<metric>` properties (dots in nested names become underscores)."""
    return {f"{prefix}{path.replace('.', '_')}": v for path, v in scalar_leaves(data).items()}


def _feature_spec_path(ftype: str, parameter: str) -> str | None:
    section, exceptions = FEATURE_PARAMETER_SOURCES.get(ftype, (None, {}))
    if parameter in exceptions:
        return exceptions[parameter]
    return f"{section}.{parameter}" if section else None


def resolve_mate_endpoint(endpoint: str, feature_names: set[str]) -> str | None:
    """The feature a mate endpoint stands for, or None.

    Order: the endpoint is itself a feature name; the alias table; the part after the last
    dot is a feature name (e.g. "handle_body.socket" -> "socket")."""
    if endpoint in feature_names:
        return endpoint
    alias = MATE_ENDPOINT_ALIASES.get(endpoint)
    if alias in feature_names:
        return alias
    tail = endpoint.rsplit(".", 1)[-1]
    if tail in feature_names:
        return tail
    return None


# ------------------------------------------------------------------ the mapping


def build_payload(src: DesignSource) -> GraphPayload:
    d, v = src.design_id, src.version
    dkey = design_key(d, v)
    base = {"design_id": d, "version": v}

    design = {
        "key": dkey,
        **base,
        "name": src.name,
        "parent_version": src.parent_version,
        "spec_sha256": src.spec_sha256,
        "created_by": src.created_by,
        "created_at": src.created_at,
        **{k: val for k, val in src.key_metrics.items() if val is not None},
    }

    features: list[dict[str, Any]] = []
    names: dict[str, dict[str, Any]] = {}
    for ordinal, raw in enumerate(src.features):
        name, ftype = raw.get("name"), raw.get("type")
        if not isinstance(name, str) or not name or not isinstance(ftype, str) or not ftype:
            raise GraphBuildError(f"feature #{ordinal} has no usable name/type: {raw!r}")
        if name in names:
            raise GraphBuildError(f"feature name {name!r} appears twice in the stored features")
        parameters = raw.get("parameters") or {}
        metrics = raw.get("metrics") or {}
        names[name] = {"type": ftype, "parameters": parameters}
        features.append(
            {
                "key": feature_key(d, v, name),
                "props": {
                    "key": feature_key(d, v, name),
                    "name": name,
                    "type": ftype,
                    **base,
                    "ordinal": ordinal,
                    "parameters_json": json.dumps(parameters, sort_keys=True),
                    "metrics_json": json.dumps(metrics, sort_keys=True),
                    **flat_properties("p_", parameters),
                    **flat_properties("m_", metrics),
                },
            }
        )

    # Parameters: every scalar leaf of the spec, plus feature-local ones with no spec leaf.
    spec_leaves = scalar_leaves(src.spec)
    parameters_by_path: dict[str, Scalar] = dict(spec_leaves)
    feature_parameters: list[dict[str, str]] = []
    owned: set[str] = set()
    for name, info in names.items():
        for pname, value in scalar_leaves(info["parameters"]).items():
            path = _feature_spec_path(info["type"], pname)
            if path is None or path not in spec_leaves:
                path = f"{LOCAL_PARAMETER_PREFIX}.{name}.{pname}"
                parameters_by_path[path] = value
            owned.add(path)
            feature_parameters.append(
                {"feature": feature_key(d, v, name), "parameter": parameter_key(d, v, path)}
            )
    parameters = [
        {
            "key": parameter_key(d, v, path),
            "props": {
                "key": parameter_key(d, v, path),
                "name": path,
                "value": value,
                **base,
            },
        }
        for path, value in sorted(parameters_by_path.items())
    ]
    design_parameter_keys = [
        parameter_key(d, v, path) for path in sorted(parameters_by_path) if path not in owned
    ]

    # Mates: both endpoints must map to a feature of this version.
    feature_names = set(names)
    mates: list[dict[str, Any]] = []
    for mate in src.mates:
        ends: list[str] = []
        for side in ("a", "b"):
            endpoint = mate.get(side)
            feature = resolve_mate_endpoint(endpoint, feature_names) if isinstance(endpoint, str) else None
            if feature is None:
                raise GraphBuildError(
                    f"mate {mate.get('a')!r} <-> {mate.get('b')!r}: endpoint {endpoint!r} does "
                    f"not map to any feature (features: {', '.join(sorted(feature_names))})"
                )
            ends.append(feature)
        mates.append(
            {
                "a": feature_key(d, v, ends[0]),
                "b": feature_key(d, v, ends[1]),
                "kind": str(mate.get("kind", "")),
                "clearance_mm": mate.get("clearance_mm"),
            }
        )

    artifacts = [
        {
            "artifact_id": a.artifact_id,
            "props": {
                "artifact_id": a.artifact_id,
                "kind": a.kind,
                "filename": a.filename,
                "sha256": a.sha256,
                "size_bytes": a.size_bytes,
                "object_key": a.object_key,
                **base,
            },
        }
        for a in src.artifacts
    ]

    agent_run = None
    if src.agent_run is not None:
        r = src.agent_run
        agent_run = {
            "event_id": r.event_id,
            "actor_type": r.actor_type,
            "actor_name": r.actor_name,
            "ts": r.ts,
            "event_type": r.event_type,
            **base,
            **({"run_id": r.run_id} if r.run_id else {}),
        }

    parent_key = None if src.parent_version is None else design_key(d, src.parent_version)
    return GraphPayload(
        key=dkey,
        parent_key=parent_key,
        design=design,
        features=features,
        parameters=parameters,
        design_parameter_keys=design_parameter_keys,
        feature_parameters=feature_parameters,
        mates=mates,
        artifacts=artifacts,
        agent_run=agent_run,
        validation_results=[
            {"key": props["key"], "props": props}
            for props in (validation_props(d, v, r) for r in src.validation_results)
        ],
    )


def comparable_graph(p: GraphPayload) -> dict[str, Any]:
    """The payload in the form diff.diff_design_graphs compares, without going through Neo4j."""
    names = {f["key"]: f["props"]["name"] for f in p.features}
    return {
        "features": {
            f["props"]["name"]: {
                "type": f["props"]["type"],
                "parameters": json.loads(f["props"]["parameters_json"]),
                "metrics": json.loads(f["props"]["metrics_json"]),
            }
            for f in p.features
        },
        "mates": [
            {
                "a": names[m["a"]],
                "b": names[m["b"]],
                "kind": m["kind"],
                "clearance_mm": m["clearance_mm"],
            }
            for m in p.mates
        ],
        "parameters": {x["props"]["name"]: x["props"]["value"] for x in p.parameters},
        "design_metrics": {k: p.design[k] for k in DESIGN_METRIC_KEYS if k in p.design},
    }


# ------------------------------------------------------------------- Neo4j writes

# Every node of a design version, whatever its label.
NODES_OF_VERSION = " UNION ALL ".join(
    f"MATCH (n:{label}) WHERE n.design_id = $design_id AND n.version = $version RETURN n"
    for label in NODE_LABELS
)
_MANAGED_OUT = f"{HAS_FEATURE}|{MATES_WITH}|{HAS_PARAMETER}|{HAS_ARTIFACT}|{PRODUCED_BY}|{DERIVED_FROM}|{VALIDATED_BY}"

COUNT_NODES = f"CALL () {{ {NODES_OF_VERSION} }} RETURN count(n) AS c"
COUNT_RELATIONSHIPS = f"CALL () {{ {NODES_OF_VERSION} }} MATCH (n)-[r]->() RETURN count(r) AS c"


def _stale_node_query(label: str) -> str:
    prop = UNIQUE_PROPERTY[label]
    return (
        f"MATCH (n:{label}) WHERE n.design_id = $design_id AND n.version = $version "
        f"AND NOT n.{prop} IN $keep DETACH DELETE n"
    )


def _write(tx: Any, p: GraphPayload) -> dict[str, int]:
    d, v = p.design["design_id"], p.design["version"]
    ids = {"design_id": d, "version": v}

    # 1. Nodes, MERGEd on their unique keys; SET n = props replaces any stale property.
    tx.run(f"MERGE (n:{DESIGN} {{key: $key}}) SET n = $props", key=p.key, props=p.design)
    tx.run(
        f"UNWIND $rows AS row MERGE (n:{FEATURE} {{key: row.key}}) SET n = row.props",
        rows=p.features,
    )
    tx.run(
        f"UNWIND $rows AS row MERGE (n:{PARAMETER} {{key: row.key}}) SET n = row.props",
        rows=p.parameters,
    )
    tx.run(
        f"UNWIND $rows AS row MERGE (n:{ARTIFACT} {{artifact_id: row.artifact_id}}) "
        f"SET n = row.props",
        rows=p.artifacts,
    )
    if p.agent_run is not None:
        tx.run(
            f"MERGE (n:{AGENT_RUN} {{event_id: $event_id}}) SET n = $props",
            event_id=p.agent_run["event_id"],
            props=p.agent_run,
        )

    tx.run(
        f"UNWIND $rows AS row MERGE (n:{VALIDATION_RESULT} {{key: row.key}}) SET n = row.props",
        rows=p.validation_results,
    )

    # 2. Nodes of this version that are no longer in the source.
    for label, keep in (
        (FEATURE, [f["key"] for f in p.features]),
        (PARAMETER, [x["key"] for x in p.parameters]),
        (ARTIFACT, [a["artifact_id"] for a in p.artifacts]),
        (AGENT_RUN, [] if p.agent_run is None else [p.agent_run["event_id"]]),
        (VALIDATION_RESULT, [r["key"] for r in p.validation_results]),
    ):
        tx.run(_stale_node_query(label), keep=keep, **ids)

    # 3. Relationships out of this version's nodes that the builder manages are recreated from
    #    scratch. Inbound DERIVED_FROM (from child versions) is untouched.
    for label in (DESIGN, FEATURE, ARTIFACT):
        tx.run(
            f"MATCH (n:{label})-[r:{_MANAGED_OUT}]->() "
            f"WHERE n.design_id = $design_id AND n.version = $version DELETE r",
            **ids,
        )

    # 4. Relationships.
    tx.run(
        f"MATCH (d:{DESIGN} {{key: $key}}) UNWIND $rows AS row "
        f"MATCH (f:{FEATURE} {{key: row.key}}) MERGE (d)-[:{HAS_FEATURE}]->(f)",
        key=p.key,
        rows=p.features,
    )
    tx.run(
        f"MATCH (d:{DESIGN} {{key: $key}}) UNWIND $keys AS k "
        f"MATCH (x:{PARAMETER} {{key: k}}) MERGE (d)-[:{HAS_PARAMETER}]->(x)",
        key=p.key,
        keys=p.design_parameter_keys,
    )
    tx.run(
        f"UNWIND $rows AS row MATCH (f:{FEATURE} {{key: row.feature}}) "
        f"MATCH (x:{PARAMETER} {{key: row.parameter}}) MERGE (f)-[:{HAS_PARAMETER}]->(x)",
        rows=p.feature_parameters,
    )
    tx.run(
        f"UNWIND $rows AS row MATCH (a:{FEATURE} {{key: row.a}}) MATCH (b:{FEATURE} {{key: row.b}}) "
        f"MERGE (a)-[r:{MATES_WITH} {{kind: row.kind}}]->(b) SET r.clearance_mm = row.clearance_mm",
        rows=p.mates,
    )
    tx.run(
        f"MATCH (d:{DESIGN} {{key: $key}}) UNWIND $ids AS id "
        f"MATCH (a:{ARTIFACT} {{artifact_id: id}}) MERGE (d)-[:{HAS_ARTIFACT}]->(a)",
        key=p.key,
        ids=[a["artifact_id"] for a in p.artifacts],
    )
    if p.agent_run is not None:
        tx.run(
            f"MATCH (r:{AGENT_RUN} {{event_id: $event_id}}) "
            f"MATCH (d:{DESIGN} {{key: $key}}) MERGE (d)-[:{PRODUCED_BY}]->(r) "
            f"WITH r UNWIND $ids AS id MATCH (a:{ARTIFACT} {{artifact_id: id}}) "
            f"MERGE (a)-[:{PRODUCED_BY}]->(r)",
            event_id=p.agent_run["event_id"],
            key=p.key,
            ids=[a["artifact_id"] for a in p.artifacts],
        )
    # Lineage, both ways: to the parent if it is in the graph, and from children that were
    # built before this version (reconcile and rebuilds can happen in any order).
    if p.parent_key is not None:
        tx.run(
            f"MATCH (d:{DESIGN} {{key: $key}}) MATCH (x:{DESIGN} {{key: $parent_key}}) "
            f"MERGE (d)-[:{DERIVED_FROM}]->(x)",
            key=p.key,
            parent_key=p.parent_key,
        )
    tx.run(
        f"MATCH (d:{DESIGN} {{key: $key}}) "
        f"MATCH (c:{DESIGN}) WHERE c.design_id = $design_id AND c.parent_version = $version "
        f"MERGE (c)-[:{DERIVED_FROM}]->(d)",
        key=p.key,
        **ids,
    )
    tx.run(
        f"MATCH (d:{DESIGN} {{key: $key}}) UNWIND $keys AS k "
        f"MATCH (x:{VALIDATION_RESULT} {{key: k}}) MERGE (d)-[:{VALIDATED_BY}]->(x)",
        key=p.key,
        keys=[r["key"] for r in p.validation_results],
    )

    nodes = tx.run(COUNT_NODES, **ids).single()["c"]
    relationships = tx.run(COUNT_RELATIONSHIPS, **ids).single()["c"]
    return {"nodes": int(nodes), "relationships": int(relationships)}


def write_design_graph(driver: Any, payload: GraphPayload) -> dict[str, int]:
    """Write the version's whole subgraph in one transaction; return its node/relationship
    counts afterwards. Safe to repeat: the result always equals the payload."""
    ensure_schema_once(driver)
    with driver.session() as session:
        return session.execute_write(_write, payload)
