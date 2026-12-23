"""The gates, the runner and the rule limits as pure functions: no database, no Neo4j."""
from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from app.graph.builder import build_payload, comparable_graph
from app.rules import Rules
from app.validation import runner
from app.validation.limits import RULES, Limit, as_number, compare_text
from app.validation.runner import overall_status, run_gates
from app.validation.types import (
    GATE_ORDER,
    GATES,
    Baseline,
    OverallStatus,
    RegressionOverride,
    RuleResult,
    RuleStatus,
    ValidationInput,
)
from tests.graph_helpers import default_design, source_from_data, variant

RULE_VALUES: dict[str, Any] = {
    "wall_thickness_min_mm": 1.0,
    "draft_angle_min_deg": 1.0,
    "handle_diameter_mm": {"min": 20, "max": 35},
    "handle_length_mm": {"min": 120, "max": 200},
    "coupling_clearance_mm": {"min": 0.1, "max": 0.3},
    "cavity_margin_min_percent": 10,
    "regression_deviation_threshold_percent": None,
    "roundtrip_volume_error_max_percent": 0.5,
    "oring_squeeze_percent": {"min": 10, "max": 30},
    "oring_groove_fill_max_percent": 85,
    "planner_gap_similarity_threshold": 0.73,
    "agent_factory_require_signoff": True,
    "agent_factory_duplicate_similarity": 0.80,
    "agent_factory_judge_min_similarity": 0.60,
}
SUFFIXES = ("end_cap_joint", "coupling_shaft")


def make_rules(**changes: Any) -> Rules:
    return Rules.model_validate({**RULE_VALUES, **changes})


def put(data: dict[str, Any], path: str, value: Any) -> None:
    """Set (or, with ..., remove) the value at a dotted path."""
    *parents, last = path.split(".")
    for key in parents:
        data = data[int(key)] if isinstance(data, list) else data[key]
    key = int(last) if isinstance(data, list) else last
    if value is ...:
        del data[key]
    else:
        data[key] = value


def inp(data: dict[str, Any] | None = None, rules: Rules | None = None, **kw: Any) -> ValidationInput:
    data = data or default_design()
    return ValidationInput(
        spec=data["spec"], metrics=data["metrics"], features=data["features"], mates=data["mates"],
        roundtrip=data["roundtrip"], rules=rules or make_rules(), **kw,
    )  # fmt: skip


def evaluate(rule: str, data: dict[str, Any], **kw: Any) -> RuleResult:
    """The one result of `rule`, from running just its gate."""
    gate = next(d.gate for d in RULES.values() if rule.startswith(d.rule))
    (found,) = [r for r in runner.EVALUATORS[gate](inp(data, **kw)) if r.rule == rule]
    assert found.gate == gate and found.gate_order == GATE_ORDER[gate]
    assert found.message.startswith(f"{rule}: ")
    return found


# ---------------------------------------------------------------- the whole run


def test_default_design_passes_all_six_gates() -> None:
    out = run_gates(inp())
    assert out.overall_status is OverallStatus.passed and len(out.results) == 20
    assert out.halted_after_gate is None and out.gates_not_run == []
    assert [g for i, g in enumerate(r.gate for r in out.results) if i == 0 or out.results[i - 1].gate != g] == [
        "geometric_validity", "dfm", "ergonomics", "assembly_fit", "sealing_ipx7", "regression",
    ]  # fmt: skip
    assert [r.gate_order for r in out.results] == sorted(r.gate_order for r in out.results)
    assert len({r.rule for r in out.results}) == 20
    measured = {r.rule: r.measured_value for r in out.results}
    assert measured["dfm.min_wall_thickness"] == 1.6 and measured["ergonomics.handle_length"] == 150
    assert measured["assembly_fit.cavity_margin"] == 16.6536
    for b in SUFFIXES:
        assert measured[f"sealing_ipx7.oring_squeeze.{b}"] == pytest.approx(13.333333)
        assert measured[f"sealing_ipx7.groove_fill.{b}"] == pytest.approx(67.97, abs=0.01)


def test_every_catalogued_rule_is_evaluated() -> None:
    seen = {r.rule for r in run_gates(inp()).results}
    assert all(any(s == rule or s.startswith(f"{rule}.") for s in seen) for rule in RULES)


# ----------------------------------------- pass / at limit / fail / missing, per rule

G = "metrics.seal.water_ingress_boundaries.0"
# rule, path, passing, exactly at a limit, failing values
NUMERIC = [
    ("geometric_validity.step_volume_error", "roundtrip.step.volume_error_percent", 0.1, [0.5], [0.51]),
    ("geometric_validity.iges_volume_error", "roundtrip.iges.volume_error_percent", 0.1, [0.5], [0.51]),
    ("dfm.min_wall_thickness", "metrics.handle.min_wall_thickness_mm", 1.6, [1.0], [0.8, 0.9999, 0.0]),
    ("dfm.min_draft_angle", "metrics.handle.measured_draft_angle_deg", 1.5, [1.0], [0.99, 0.0, -1.0]),
    ("ergonomics.handle_diameter", "spec.handle.grip_diameter_mm", 26, [20, 35], [19.9, 35.1]),
    ("ergonomics.handle_length", "spec.handle.length_mm", 150, [120, 200], [119.9, 200.1]),
    ("assembly_fit.coupling_clearance", "metrics.coupling.diametral_clearance_mm", 0.2, [0.1, 0.3, 0.1 + 0.2], [0.09, 0.31]),
    ("assembly_fit.cavity_margin", "metrics.cavity.margin_percent", 16.65, [10], [9.99, -5]),
    # ring 1.5, clearance 0.2: squeeze is 10 % at a groove 1.25 deep and 30 % at 0.95
    ("sealing_ipx7.oring_squeeze.end_cap_joint", f"{G}.groove_depth_mm", 1.2, [1.25, 0.95], [1.26, 0.94, 3]),
    ("sealing_ipx7.groove_fill.end_cap_joint", f"{G}.groove_width_mm", 2.0, [], [1.59]),
]  # fmt: skip


@pytest.mark.parametrize(("rule", "path", "good", "limits", "bad"), NUMERIC, ids=[n[0] for n in NUMERIC])
def test_numeric_rules(rule: str, path: str, good: float, limits: list[float], bad: list[float]) -> None:
    for value, status in [(good, "pass"), *((v, "pass") for v in limits), *((v, "fail") for v in bad)]:
        data = default_design()
        put(data, path, value)
        r = evaluate(rule, data)
        assert r.status == status, (value, r.message)
        assert r.measured_value is not None and r.threshold is not None
        assert r.unit in r.message and "measured " in r.message
    for absent in (..., None, "1.6", True, float("nan")):
        data = default_design()
        put(data, path, absent)
        r = evaluate(rule, data)
        assert r.status == "flag" and r.measured_value is None
        assert "missing" in r.message and path.split(".")[-1] in r.message
        assert r.threshold is not None


def test_groove_fill_exactly_at_its_limit_passes() -> None:
    data = default_design()
    fill = evaluate("sealing_ipx7.groove_fill.end_cap_joint", data).measured_value
    at, below = make_rules(oring_groove_fill_max_percent=fill), make_rules(oring_groove_fill_max_percent=fill - 0.001)
    assert evaluate("sealing_ipx7.groove_fill.end_cap_joint", data, rules=at).status == "pass"
    assert evaluate("sealing_ipx7.groove_fill.end_cap_joint", data, rules=below).status == "fail"


EXACT = [
    ("geometric_validity.brep_valid", "metrics.parts.end_cap.is_valid", False, False),
    ("geometric_validity.solids_per_part", "metrics.parts.end_cap.solid_count", 2, 2),
    ("geometric_validity.step_solids", "roundtrip.step.solids", 2, 2),
    ("geometric_validity.iges_solids", "roundtrip.iges.solids", 0, 0),
    ("assembly_fit.cavity_inside_body", "metrics.cavity.fits_inside_body", False, False),
    ("sealing_ipx7.groove_present.end_cap_joint", f"{G}.groove_present", False, False),
]


@pytest.mark.parametrize(("rule", "path", "bad", "measured"), EXACT, ids=[e[0] for e in EXACT])
def test_exact_rules(rule: str, path: str, bad: Any, measured: Any) -> None:
    assert evaluate(rule, default_design()).status == "pass"
    data = default_design()
    put(data, path, bad)
    r = evaluate(rule, data)
    assert r.status == "fail" and r.measured_value == measured and set(r.threshold) == {"equals"}
    assert "measured" in r.message and "required" in r.message
    put(data, path, ...)
    r = evaluate(rule, data)
    assert r.status == "flag" and r.measured_value is None and "missing" in r.message


def test_messages_name_rule_value_unit_and_threshold() -> None:
    data = default_design()
    put(data, "metrics.handle.min_wall_thickness_mm", 0.8)
    assert evaluate("dfm.min_wall_thickness", data).message == (
        "dfm.min_wall_thickness: measured 0.80 mm < minimum 1.00 mm"
    )
    put(data, "spec.handle.grip_diameter_mm", 40)
    assert evaluate("ergonomics.handle_diameter", data).message == (
        "ergonomics.handle_diameter: measured 40.00 mm > maximum 35.00 mm"
    )
    put(data, "metrics.parts.end_cap.is_valid", False)
    assert evaluate("geometric_validity.brep_valid", data).message == (
        "geometric_validity.brep_valid: measured false, required true (invalid: end_cap)"
    )
    # a value that would round to its limit is printed in full
    assert compare_text(0.9999999, Limit(minimum=1.0), "mm") == "0.9999999 mm < minimum 1.00 mm"


def test_a_failed_part_outranks_a_missing_one() -> None:
    data = default_design()
    put(data, "metrics.parts.end_cap.is_valid", False)
    put(data, "metrics.parts.brush_head", ...)
    assert evaluate("geometric_validity.brep_valid", data).status == "fail"


def test_empty_data_flags_every_rule_and_passes_none_but_the_first_version_rule() -> None:
    empty = {"spec": {}, "metrics": {}, "features": [], "mates": [], "roundtrip": {}}
    out = run_gates(inp(empty))
    assert out.overall_status is OverallStatus.passed_with_flags and out.gates_not_run == []
    assert [r.rule for r in out.results if r.status != "flag"] == ["regression.max_deviation"]


def test_as_number() -> None:
    assert as_number(1) == 1 and as_number(0.0) == 0.0
    for bad in (True, None, "1", [], float("inf"), float("nan"), 10**400):
        assert as_number(bad) is None


# -------------------------------------------------------------------- sealing


def test_sealing_details_hold_the_worst_case_which_is_not_gated() -> None:
    r = evaluate("sealing_ipx7.oring_squeeze.coupling_shaft", default_design())
    assert r.status == "pass" and r.measured_value == pytest.approx(13.333333)
    assert r.details["worst_case_off_centre_squeeze_percent"] == pytest.approx(6.666667)
    assert r.details["gap_mm"] == 1.3 and "6.6" not in r.message


def test_squeeze_reacts_to_the_joint_clearance() -> None:
    data = default_design()
    next(m for m in data["mates"] if m["a"] == "end_cap.o_ring_groove")["clearance_mm"] = 0.4
    assert evaluate("sealing_ipx7.oring_squeeze.end_cap_joint", data).status == "fail"
    assert evaluate("sealing_ipx7.oring_squeeze.coupling_shaft", data).status == "pass"


def test_missing_seal_mate_flags_squeeze_and_fill() -> None:
    data = default_design()
    data["mates"] = [m for m in data["mates"] if m["kind"] != "seal"]
    r = evaluate("sealing_ipx7.oring_squeeze.end_cap_joint", data)
    assert r.status == "flag" and "seal mate at end_cap_joint" in r.message


def test_absent_groove_fails_and_its_size_is_flagged() -> None:
    data = default_design()
    data["metrics"]["seal"]["water_ingress_boundaries"][1] = {
        "name": "coupling_shaft", "groove_present": False, "groove_width_mm": None, "groove_depth_mm": None,
    }  # fmt: skip
    assert evaluate("sealing_ipx7.groove_present.coupling_shaft", data).status == "fail"
    assert evaluate("sealing_ipx7.oring_squeeze.coupling_shaft", data).status == "flag"
    assert evaluate("sealing_ipx7.groove_present.end_cap_joint", data).status == "pass"


def test_a_boundary_that_is_not_stored_is_flagged_not_skipped() -> None:
    data = default_design()
    del data["metrics"]["seal"]["water_ingress_boundaries"][1]
    for rule in ("groove_present", "oring_squeeze", "groove_fill"):
        assert evaluate(f"sealing_ipx7.{rule}.coupling_shaft", data).status == "flag"


def test_sealing_not_requested_is_flagged() -> None:
    data = variant(drop_grooves=True)
    data["metrics"]["seal"]["water_ingress_boundaries"] = []
    results = runner.EVALUATORS["sealing_ipx7"](inp(data))
    assert len(results) == 6 and {r.status for r in results} == {RuleStatus.flagged}
    assert all("sealing not requested, not checked" in r.message for r in results)


def test_every_sealing_message_says_it_is_only_a_proxy() -> None:
    for data in (default_design(), {**default_design(), "mates": []}):
        for r in runner.EVALUATORS["sealing_ipx7"](inp(data)):
            assert "real IPX7 needs a physical immersion test" in r.message


# ------------------------------------------------------------------ regression

RULE = "regression.max_deviation"


def comparable(data: dict[str, Any], **metrics: Any) -> dict[str, Any]:
    g = comparable_graph(build_payload(source_from_data(data)))
    g["design_metrics"] = {
        "total_volume_mm3": 50000.0, "min_wall_thickness_mm": 1.6, "margin_percent": 16.0,
        "head_angle_deg": 10.0, "parts_valid": True, **metrics,
    }  # fmt: skip
    return {**g, "design_metrics": {k: v for k, v in g["design_metrics"].items() if v is not ...}}


def regression(
    threshold: float | None, before: dict[str, Any], after: dict[str, Any], override: RegressionOverride | None = None
) -> RuleResult:
    return evaluate(
        RULE, default_design(), rules=make_rules(regression_deviation_threshold_percent=threshold),
        graph=after, baseline=Baseline(3, before), regression_override=override,
    )  # fmt: skip


def test_regression_without_a_baseline_passes() -> None:
    for threshold in (None, 1.0):
        r = evaluate(RULE, default_design(), rules=make_rules(regression_deviation_threshold_percent=threshold))
        assert r.status == "pass" and r.measured_value is None and r.threshold == threshold
        assert "this version becomes the baseline" in r.message


def test_regression_with_the_threshold_on_hold_flags_and_records() -> None:
    after = comparable(variant(wall=2.2), min_wall_thickness_mm=2.2, total_volume_mm3=54000.0)
    r = regression(None, comparable(variant()), after)
    assert r.status == "flag" and r.threshold is None and r.measured_value == 37.5
    assert "threshold not configured (on hold); deviation recorded" in r.message
    d = r.details
    assert d["baseline_version"] == 3 and d["features_added"] == d["features_removed"] == 0
    assert d["deviations"]["min_wall_thickness_mm"]["deviation"] == 37.5
    assert d["deviations"]["total_volume_mm3"]["deviation"] == 8.0
    assert d["deviations"]["head_angle_deg"]["deviation"] == 0.0
    assert d["parameters_changed"] == [{"name": "handle.wall_thickness_mm", "from": 1.6, "to": 2.2}]


def test_regression_threshold_over_at_and_under() -> None:
    before, after = comparable(variant()), comparable(variant(), total_volume_mm3=49000.0)
    over = regression(1.0, before, after)
    assert over.status == "fail" and over.measured_value == 2.0 and over.threshold == 1.0
    assert "measured 2.00 % > maximum 1.00 %" in over.message and "version 3" in over.message
    assert regression(2.0, before, after).status == "pass"
    assert regression(2.1, before, after).status == "pass"
    assert regression(0.0, before, before).status == "pass"


def test_regression_override_turns_a_failure_into_a_flag() -> None:
    before, after = comparable(variant()), comparable(variant(), total_volume_mm3=49000.0)
    override = RegressionOverride("intentional", "operator")
    r = regression(1.0, before, after, override)
    assert r.status == "flag" and "accepted by override from operator: intentional" in r.message
    assert "2.00 % > maximum 1.00 %" in r.message
    assert r.details["override"] == {"reason": "intentional", "approved_by": "operator"}
    within = regression(5.0, before, after, override)  # not needed: an ordinary pass
    assert within.status == "pass" and "override" not in within.message


def test_regression_from_a_zero_baseline_uses_the_absolute_difference() -> None:
    r = regression(1.0, comparable(variant(), head_angle_deg=0.0), comparable(variant(), head_angle_deg=-2.0))
    assert r.status == "fail" and r.measured_value == 2.0
    assert r.details["deviations"]["head_angle_deg"]["basis"] == "absolute"


def test_regression_with_a_missing_metric_never_passes() -> None:
    before, partial = comparable(variant()), comparable(variant(), margin_percent=...)
    r = regression(5.0, before, partial)
    assert r.status == "flag" and "not measured: margin_percent" in r.message
    worse = comparable(variant(), margin_percent=..., total_volume_mm3=10.0)
    assert regression(5.0, before, worse).status == "fail"


def test_regression_with_an_incomparable_baseline_is_flagged() -> None:
    r = evaluate(RULE, default_design(), baseline_error="mate 'x' does not map")
    assert r.status == "flag" and "mate 'x' does not map" in r.message


def test_regression_counts_feature_changes() -> None:
    r = regression(None, comparable(variant()), comparable(variant(drop_grooves=True)))
    assert r.details["features_removed"] == 2 and r.details["features_added"] == 0


# -------------------------------------------------------------- halting, overall


def with_failure(path: str, value: Any) -> dict[str, Any]:
    data = default_design()
    put(data, path, value)
    return data


@pytest.mark.parametrize("halt", [False, True])
def test_a_gate_1_failure_always_halts(halt: bool) -> None:
    out = run_gates(inp(with_failure("metrics.parts.end_cap.is_valid", False)), halt_on_fail=halt)
    assert out.overall_status is OverallStatus.failed and out.halted_after_gate == "geometric_validity"
    assert out.gates_not_run == list(GATES[1:]) and {r.gate for r in out.results} == {"geometric_validity"}
    assert len(out.results) == 6  # the rest of the failing gate is still evaluated


def test_a_gate_1_flag_does_not_halt() -> None:
    out = run_gates(inp(with_failure("metrics.parts.end_cap.is_valid", ...)), halt_on_fail=True)
    assert out.halted_after_gate is None and out.overall_status is OverallStatus.passed_with_flags


def test_halt_on_fail_stops_after_the_failing_gate() -> None:
    data = with_failure("metrics.handle.min_wall_thickness_mm", 0.8)
    out = run_gates(inp(data))
    assert out.overall_status is OverallStatus.failed and len(out.results) == 20 and out.gates_not_run == []
    out = run_gates(inp(data), halt_on_fail=True)
    assert out.halted_after_gate == "dfm" and len(out.results) == 8
    assert out.gates_not_run == ["ergonomics", "assembly_fit", "sealing_ipx7", "regression"]


def test_a_failure_in_the_last_gate_halts_nothing() -> None:
    out = run_gates(
        inp(
            rules=make_rules(regression_deviation_threshold_percent=1.0),
            graph=comparable(variant(), total_volume_mm3=1.0),
            baseline=Baseline(1, comparable(variant())),
        ),
        halt_on_fail=True,
    )
    assert out.overall_status is OverallStatus.failed
    assert out.halted_after_gate is None and out.gates_not_run == []


def test_gates_run_in_order_and_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []

    def fake(gate: str) -> Callable[[ValidationInput], list[RuleResult]]:
        def run(_: ValidationInput) -> list[RuleResult]:
            ran.append(gate)
            status = RuleStatus.failed if gate == "assembly_fit" else RuleStatus.passed
            return [RuleResult(gate, GATE_ORDER[gate], f"{gate}.x", "", status, 1, None, 1, "m")]

        return run

    for gate in reversed(GATES):
        monkeypatch.setitem(runner.EVALUATORS, gate, fake(gate))
    run_gates(inp())
    assert ran == list(GATES)
    ran.clear()
    run_gates(inp(), halt_on_fail=True)
    assert ran == list(GATES[:4])


def test_overall_status() -> None:
    base = run_gates(inp()).results[0]

    def of(*statuses: str) -> str:
        return overall_status([RuleResult(**{**base.__dict__, "status": RuleStatus(s)}) for s in statuses]).value

    assert of("pass", "pass") == "passed" and of("pass", "flag") == "passed_with_flags"
    assert of("flag", "fail", "pass") == "failed"


def test_the_input_is_not_modified() -> None:
    data = default_design()
    before = copy.deepcopy(data)
    run_gates(inp(data))
    assert data == before
