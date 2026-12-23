"""Gate 6: how far the key metrics moved from the last validated version of the same design."""
from __future__ import annotations

from typing import Any

from app.graph.diff import DESIGN_METRIC_KEYS, diff_design_graphs
from app.validation.limits import RULES, as_number, compare_text, fmt, result, threshold_of
from app.validation.types import RuleResult, RuleStatus, ValidationInput

RULE = "regression.max_deviation"


def evaluate(inp: ValidationInput) -> list[RuleResult]:
    configured = inp.rules.regression_deviation_threshold_percent is not None
    threshold = threshold_of(RULE, inp.rules) if configured else None

    if inp.baseline_error is not None:
        text = f"not measured: the baseline cannot be compared: {inp.baseline_error}"
        return [result(RULE, RuleStatus.flagged, None, threshold, text)]
    if inp.baseline is None:
        text = "no earlier validated version; this version becomes the baseline"
        return [result(RULE, RuleStatus.passed, None, threshold, text)]
    if inp.graph is None:
        text = "not measured: the graph of this version is missing"
        return [result(RULE, RuleStatus.flagged, None, threshold, text)]

    base = inp.baseline
    diff = diff_design_graphs(base.graph, inp.graph)
    deviations, absent = _deviations(
        base.graph["design_metrics"], inp.graph["design_metrics"], diff["design_metrics_changed"]
    )
    details: dict[str, Any] = {
        "baseline_version": base.version,
        "deviations": deviations,
        "missing_metrics": absent,
        "metrics_changed": diff["design_metrics_changed"],
        "features_added": diff["summary"]["features_added"],
        "features_removed": diff["summary"]["features_removed"],
        "features_changed": diff["summary"]["features_changed"],
        "mates_changed": diff["summary"]["mates_changed"],
        "parameters_changed": diff["parameters_changed"],
    }
    override = inp.regression_override
    if override is not None:
        details["override"] = {"reason": override.reason, "approved_by": override.approved_by}
    if not deviations:
        text = f"not measured: no key metric is stored for both versions ({', '.join(absent)})"
        return [result(RULE, RuleStatus.flagged, None, threshold, text, details=details)]

    worst = max(deviations, key=lambda k: deviations[k]["deviation"])
    largest = deviations[worst]["deviation"]
    d = deviations[worst]
    context = (
        f"largest change is {worst} {fmt(d['baseline'])} -> {fmt(d['current'])} "
        f"against baseline version {base.version}"
    )
    gap = f"; not measured: {', '.join(absent)}" if absent else ""

    if not configured:
        text = (
            f"threshold not configured (on hold); deviation recorded: measured "
            f"{fmt(largest)} %, {context}{gap}"
        )
        return [result(RULE, RuleStatus.flagged, largest, None, text, details=details)]

    limit_of = RULES[RULE].limit
    assert limit_of is not None
    limit = limit_of(inp.rules)
    text = f"measured {compare_text(largest, limit, '%')}, {context}{gap}"
    if limit.allows(largest):
        status = RuleStatus.flagged if absent else RuleStatus.passed
    elif override is not None:
        status = RuleStatus.flagged
        text += f"; accepted by override from {override.approved_by}: {override.reason}"
    else:
        status = RuleStatus.failed
    return [result(RULE, status, largest, threshold, text, details=details)]


def _deviations(
    before: dict[str, Any], after: dict[str, Any], changed: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Per numeric metric: baseline, current and |deviation| in percent of the baseline (or the
    absolute difference if the baseline is 0). Also the names that are missing on either side.

    A bool (parts_valid) has no percentage; a change of it is in details["metrics_changed"]."""
    found: dict[str, dict[str, Any]] = {}
    absent: list[str] = []
    for key in DESIGN_METRIC_KEYS:
        if isinstance(before.get(key), bool) and isinstance(after.get(key), bool):
            continue
        a, b = as_number(before.get(key)), as_number(after.get(key))
        if a is None or b is None:
            absent.append(key)
            continue
        if key not in changed:  # equal within the diff's tolerance
            deviation = 0.0
        else:
            deviation = round(abs(b - a) / abs(a) * 100 if a != 0 else abs(b - a), 6)
        found[key] = {
            "baseline": a,
            "current": b,
            "deviation": deviation,
            "basis": "percent" if a != 0 else "absolute",
        }
    return found, absent
