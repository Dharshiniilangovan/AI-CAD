"""Comparing two design graphs. Pure functions: no Neo4j, no database."""
from __future__ import annotations

import math
from typing import Any

REL_TOL = 1e-9

# Scalar metrics copied onto the Design node.
DESIGN_METRIC_KEYS = (
    "total_volume_mm3",
    "min_wall_thickness_mm",
    "margin_percent",
    "head_angle_deg",
    "parts_valid",
)


def values_equal(a: Any, b: Any) -> bool:
    """Equality where numbers match within a relative tolerance of 1e-9.

    Booleans only equal booleans (True is not 1); lists and dicts compare element-wise."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b or math.isclose(a, b, rel_tol=REL_TOL, abs_tol=0.0)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(values_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(values_equal(a[k], b[k]) for k in a)
    return bool(a == b)


def diff_mapping(a: dict[str, Any], b: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{name: {"from": x, "to": y}} for every name whose value differs (None if absent)."""
    changed: dict[str, dict[str, Any]] = {}
    for name in sorted(a.keys() | b.keys()):
        in_a, in_b = name in a, name in b
        if in_a and in_b and values_equal(a[name], b[name]):
            continue
        changed[name] = {"from": a.get(name), "to": b.get(name)}
    return changed


def _mate_index(mates: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    return {(m["a"], m["b"], m["kind"]): m for m in mates}


def diff_design_graphs(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """What changed from design graph `a` to design graph `b`.

    A design graph is {"features": {name: {"type", "parameters", "metrics"}},
    "mates": [{"a", "b", "kind", "clearance_mm"}], "parameters": {dotted.path: value},
    "design_metrics": {name: value}}."""
    fa, fb = a["features"], b["features"]
    added = [{"name": n, "type": fb[n]["type"]} for n in fb if n not in fa]
    removed = [{"name": n, "type": fa[n]["type"]} for n in fa if n not in fb]

    changed: list[dict[str, Any]] = []
    unchanged = 0
    for name in fb:
        if name not in fa:
            continue
        parameters = diff_mapping(fa[name]["parameters"], fb[name]["parameters"])
        metrics = diff_mapping(fa[name]["metrics"], fb[name]["metrics"])
        entry: dict[str, Any] = {"feature": name, "parameters": parameters, "metrics": metrics}
        if fa[name]["type"] != fb[name]["type"]:
            entry["type"] = {"from": fa[name]["type"], "to": fb[name]["type"]}
        if parameters or metrics or "type" in entry:
            changed.append(entry)
        else:
            unchanged += 1

    ma, mb = _mate_index(a["mates"]), _mate_index(b["mates"])
    mates_changed: list[dict[str, Any]] = []
    for key in sorted(ma.keys() | mb.keys()):
        x, y = ma.get(key), mb.get(key)
        if x is not None and y is not None and values_equal(
            x.get("clearance_mm"), y.get("clearance_mm")
        ):
            continue
        change = "added" if x is None else "removed" if y is None else "changed"
        mates_changed.append(
            {
                "a": key[0],
                "b": key[1],
                "kind": key[2],
                "change": change,
                "clearance_mm": {
                    "from": None if x is None else x.get("clearance_mm"),
                    "to": None if y is None else y.get("clearance_mm"),
                },
            }
        )

    parameters_changed = [
        {"name": name, **change}
        for name, change in diff_mapping(a["parameters"], b["parameters"]).items()
    ]
    design_metrics_changed = diff_mapping(a["design_metrics"], b["design_metrics"])

    return {
        "features_added": added,
        "features_removed": removed,
        "features_changed": changed,
        "mates_changed": mates_changed,
        "parameters_changed": parameters_changed,
        "design_metrics_changed": design_metrics_changed,
        "summary": {
            "features_added": len(added),
            "features_removed": len(removed),
            "features_changed": len(changed),
            "features_unchanged": unchanged,
            "mates_changed": len(mates_changed),
            "parameters_changed": len(parameters_changed),
            "feature_parameters_changed": sum(len(c["parameters"]) for c in changed),
            "feature_metrics_changed": sum(len(c["metrics"]) for c in changed),
            "design_metrics_changed": len(design_metrics_changed),
        },
    }
