"""Read queries. Every value is a parameter; labels and types come from app.graph.schema."""
from __future__ import annotations

import json
from typing import Any

from app.graph.builder import NODES_OF_VERSION, design_key, feature_key
from app.graph.diff import DESIGN_METRIC_KEYS
from app.graph.schema import (
    AGENT_RUN,
    DERIVED_FROM,
    DESIGN,
    FEATURE,
    HAS_FEATURE,
    NODE_LABELS,
    PRODUCED_BY,
    UNIQUE_PROPERTY,
)


def logical_id(labels: list[str], props: dict[str, Any]) -> str:
    """A stable id for a node: its label and its unique property (not Neo4j's internal id)."""
    label = next(label for label in NODE_LABELS if label in labels)
    return f"{label}:{props[UNIQUE_PROPERTY[label]]}"


def edge_id(source: str, rel_type: str, target: str, props: dict[str, Any]) -> str:
    suffix = f"|{props['kind']}" if "kind" in props else ""
    return f"{source}|{rel_type}|{target}{suffix}"


# ------------------------------------------------------------------ subgraph


def _read_subgraph(tx: Any, design_id: str, version: int) -> dict[str, Any] | None:
    params = {"design_id": design_id, "version": version}
    if tx.run(f"MATCH (d:{DESIGN} {{key: $key}}) RETURN d.key AS k", key=design_key(design_id, version)).single() is None:
        return None
    nodes: dict[str, dict[str, Any]] = {}
    by_element: dict[str, str] = {}

    def add(element_id: str, labels: list[str], props: dict[str, Any]) -> str:
        nid = logical_id(labels, props)
        by_element[element_id] = nid
        nodes.setdefault(nid, {"id": nid, "labels": list(labels), "properties": dict(props)})
        return nid

    for rec in tx.run(
        f"CALL () {{ {NODES_OF_VERSION} }} RETURN elementId(n) AS eid, labels(n) AS labels, "
        f"properties(n) AS props",
        **params,
    ):
        add(rec["eid"], rec["labels"], rec["props"])

    edges: dict[str, dict[str, Any]] = {}
    for rec in tx.run(
        f"CALL () {{ {NODES_OF_VERSION} }} MATCH (n)-[r]->(m) RETURN elementId(n) AS s, type(r) AS t, "
        f"properties(r) AS props, elementId(m) AS e, labels(m) AS mlabels, properties(m) AS mprops",
        **params,
    ):
        # The only edge that leaves the version is DERIVED_FROM; its parent node comes along.
        target = by_element.get(rec["e"]) or add(rec["e"], rec["mlabels"], rec["mprops"])
        source = by_element[rec["s"]]
        eid = edge_id(source, rec["t"], target, rec["props"])
        edges[eid] = {
            "id": eid,
            "type": rec["t"],
            "source": source,
            "target": target,
            "properties": dict(rec["props"]),
        }

    order = {label: i for i, label in enumerate(NODE_LABELS)}
    return {
        "nodes": sorted(nodes.values(), key=lambda n: (order[n["labels"][0]], n["id"])),
        "edges": sorted(edges.values(), key=lambda e: (e["type"], e["id"])),
    }


def read_subgraph(driver: Any, design_id: str, version: int) -> dict[str, Any] | None:
    """{"nodes": [...], "edges": [...]} of a design version, None if it is not in the graph."""
    with driver.session() as session:
        return session.execute_read(_read_subgraph, design_id, version)


def design_graph_from_subgraph(sub: dict[str, Any], design_id: str, version: int) -> dict[str, Any]:
    """The comparable form of a subgraph (see diff.diff_design_graphs)."""
    own = design_key(design_id, version)
    by_id = {n["id"]: n for n in sub["nodes"]}
    design = next(n for n in sub["nodes"] if n["id"] == f"{DESIGN}:{own}")["properties"]

    features = sorted(
        (n["properties"] for n in sub["nodes"] if FEATURE in n["labels"]),
        key=lambda p: p.get("ordinal", 0),
    )
    feature_names = {n["id"]: n["properties"]["name"] for n in sub["nodes"] if FEATURE in n["labels"]}
    return {
        "design": design,
        "features": {
            p["name"]: {
                "type": p["type"],
                "parameters": json.loads(p.get("parameters_json") or "{}"),
                "metrics": json.loads(p.get("metrics_json") or "{}"),
            }
            for p in features
        },
        "mates": [
            {
                "a": feature_names[e["source"]],
                "b": feature_names[e["target"]],
                "kind": e["properties"].get("kind", ""),
                "clearance_mm": e["properties"].get("clearance_mm"),
            }
            for e in sub["edges"]
            if e["type"] == "MATES_WITH"
        ],
        "parameters": {
            n["properties"]["name"]: n["properties"]["value"]
            for n in sub["nodes"]
            if n["labels"] == ["Parameter"]
        },
        "design_metrics": {k: design[k] for k in DESIGN_METRIC_KEYS if k in design},
        "_nodes": len(by_id),
    }


def read_design_graph(driver: Any, design_id: str, version: int) -> dict[str, Any] | None:
    sub = read_subgraph(driver, design_id, version)
    return None if sub is None else design_graph_from_subgraph(sub, design_id, version)


# --------------------------------------------------------------------- features


def _read_features(tx: Any, design_id: str, version: int, ftype: str | None) -> list[dict[str, Any]] | None:
    if tx.run(f"MATCH (d:{DESIGN} {{key: $key}}) RETURN d.key AS k", key=design_key(design_id, version)).single() is None:
        return None
    rows = tx.run(
        f"MATCH (:{DESIGN} {{key: $key}})-[:{HAS_FEATURE}]->(f:{FEATURE}) "
        f"WHERE $type IS NULL OR f.type = $type RETURN properties(f) AS props ORDER BY f.ordinal",
        key=design_key(design_id, version),
        type=ftype,
    )
    return [
        {
            "name": r["props"]["name"],
            "type": r["props"]["type"],
            "parameters": json.loads(r["props"].get("parameters_json") or "{}"),
            "metrics": json.loads(r["props"].get("metrics_json") or "{}"),
        }
        for r in rows
    ]


def read_features(driver: Any, design_id: str, version: int, ftype: str | None) -> list[dict[str, Any]] | None:
    with driver.session() as session:
        return session.execute_read(_read_features, design_id, version, ftype)


# ---------------------------------------------------------------------- lineage


def _read_lineage(tx: Any, design_id: str, version: int | None) -> list[dict[str, Any]] | None:
    if version is None:
        rec = tx.run(
            f"MATCH (d:{DESIGN}) WHERE d.design_id = $design_id RETURN max(d.version) AS v",
            design_id=design_id,
        ).single()
        version = rec["v"]
        if version is None:
            return None
    start = design_key(design_id, version)
    if tx.run(f"MATCH (d:{DESIGN} {{key: $key}}) RETURN d.key AS k", key=start).single() is None:
        return None
    rows = tx.run(
        f"MATCH (:{DESIGN} {{key: $key}})-[:{DERIVED_FROM}*0..1000]->(a:{DESIGN}) "
        f"RETURN DISTINCT properties(a) AS props ORDER BY props.version DESC",
        key=start,
    )
    return [r["props"] for r in rows]


def read_lineage(driver: Any, design_id: str, version: int | None) -> list[dict[str, Any]] | None:
    with driver.session() as session:
        return session.execute_read(_read_lineage, design_id, version)


# ------------------------------------------------------------------- provenance


def _read_provenance(tx: Any, design_id: str, version: int, feature_name: str) -> dict[str, Any]:
    rec = tx.run(
        f"OPTIONAL MATCH (d:{DESIGN} {{key: $dkey}})-[:{HAS_FEATURE}]->(f:{FEATURE} {{key: $fkey}}) "
        f"OPTIONAL MATCH (d)-[:{PRODUCED_BY}]->(r:{AGENT_RUN}) "
        f"RETURN f IS NOT NULL AS feature, properties(r) AS run",
        dkey=design_key(design_id, version),
        fkey=feature_key(design_id, version, feature_name),
    ).single()
    return {"feature": bool(rec["feature"]), "run": rec["run"]}


def read_provenance(driver: Any, design_id: str, version: int, feature_name: str) -> dict[str, Any]:
    with driver.session() as session:
        return session.execute_read(_read_provenance, design_id, version, feature_name)


# ------------------------------------------------------------------------ stats


def _read_stats(tx: Any) -> dict[str, dict[str, int]]:
    nodes = {
        r["label"]: r["n"]
        for r in tx.run("MATCH (n) UNWIND labels(n) AS label RETURN label, count(*) AS n ORDER BY label")
    }
    rels = {
        r["type"]: r["n"]
        for r in tx.run("MATCH ()-[r]->() RETURN type(r) AS type, count(*) AS n ORDER BY type")
    }
    return {"nodes": nodes, "relationships": rels}


def read_stats(driver: Any) -> dict[str, dict[str, int]]:
    with driver.session() as session:
        return session.execute_read(_read_stats)


def _read_design_keys(tx: Any) -> set[str]:
    return {r["k"] for r in tx.run(f"MATCH (d:{DESIGN}) RETURN d.key AS k")}


def read_design_keys(driver: Any) -> set[str]:
    with driver.session() as session:
        return session.execute_read(_read_design_keys)
