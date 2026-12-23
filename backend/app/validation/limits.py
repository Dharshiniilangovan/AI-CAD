"""The catalogue of rules and the one place where a value is compared with a limit.

The gates and the guardrail both use these definitions, so they cannot disagree on a threshold."""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.rules import Range, Rules
from app.validation.types import (
    ASSEMBLY_FIT,
    DFM,
    ERGONOMICS,
    GATE_ORDER,
    GEOMETRIC_VALIDITY,
    REGRESSION,
    SEALING_IPX7,
    RuleResult,
    RuleStatus,
)

# Limits are inclusive. The tolerance only absorbs floating-point noise, so that a value that is
# exactly at its limit passes (0.1 computed as 0.09999999999999998).
REL_TOL = 1e-9


@dataclass(frozen=True)
class Limit:
    minimum: float | None = None
    maximum: float | None = None

    def below(self, value: float) -> bool:
        m = self.minimum
        return m is not None and value < m and not math.isclose(value, m, rel_tol=REL_TOL)

    def above(self, value: float) -> bool:
        m = self.maximum
        return m is not None and value > m and not math.isclose(value, m, rel_tol=REL_TOL)

    def allows(self, value: float) -> bool:
        return not self.below(value) and not self.above(value)

    @property
    def threshold(self) -> float | dict[str, float]:
        """As stored and returned: a number if one-sided, {"min", "max"} for a range."""
        if self.minimum is not None and self.maximum is not None:
            return {"min": self.minimum, "max": self.maximum}
        limit = self.minimum if self.minimum is not None else self.maximum
        assert limit is not None
        return limit


def _range(r: Range) -> Limit:
    return Limit(r.min, r.max)


@dataclass(frozen=True)
class RuleDef:
    rule: str
    gate: str
    description: str
    unit: str | None = None
    rules_key: str | None = None
    limit: Callable[[Rules], Limit] | None = None


_DEFS = (
    RuleDef(
        "geometric_validity.brep_valid",
        GEOMETRIC_VALIDITY,
        "Every part is a valid closed solid (OpenCascade's B-rep check)",
    ),
    RuleDef(
        "geometric_validity.solids_per_part",
        GEOMETRIC_VALIDITY,
        "Every part is exactly one solid",
        "solids",
    ),
    RuleDef(
        "geometric_validity.step_solids",
        GEOMETRIC_VALIDITY,
        "The STEP file reads back with one solid per part",
        "solids",
    ),
    RuleDef(
        "geometric_validity.step_volume_error",
        GEOMETRIC_VALIDITY,
        "The STEP file reads back with the modelled volume",
        "%",
        "roundtrip_volume_error_max_percent",
        lambda r: Limit(maximum=r.roundtrip_volume_error_max_percent),
    ),
    RuleDef(
        "geometric_validity.iges_solids",
        GEOMETRIC_VALIDITY,
        "The IGES file reads back with one solid per part",
        "solids",
    ),
    RuleDef(
        "geometric_validity.iges_volume_error",
        GEOMETRIC_VALIDITY,
        "The IGES file reads back with the modelled volume",
        "%",
        "roundtrip_volume_error_max_percent",
        lambda r: Limit(maximum=r.roundtrip_volume_error_max_percent),
    ),
    RuleDef(
        "dfm.min_wall_thickness",
        DFM,
        "Minimum wall of the handle shell",
        "mm",
        "wall_thickness_min_mm",
        lambda r: Limit(minimum=r.wall_thickness_min_mm),
    ),
    RuleDef(
        "dfm.min_draft_angle",
        DFM,
        "Draft angle of the handle cone",
        "deg",
        "draft_angle_min_deg",
        lambda r: Limit(minimum=r.draft_angle_min_deg),
    ),
    RuleDef(
        "ergonomics.handle_diameter",
        ERGONOMICS,
        "Outer diameter of the handle at mid-length",
        "mm",
        "handle_diameter_mm",
        lambda r: _range(r.handle_diameter_mm),
    ),
    RuleDef(
        "ergonomics.handle_length",
        ERGONOMICS,
        "Length of the handle, end cap included (not the whole assembly)",
        "mm",
        "handle_length_mm",
        lambda r: _range(r.handle_length_mm),
    ),
    RuleDef(
        "assembly_fit.coupling_clearance",
        ASSEMBLY_FIT,
        "Diametral clearance between brush-head stem and socket",
        "mm",
        "coupling_clearance_mm",
        lambda r: _range(r.coupling_clearance_mm),
    ),
    RuleDef(
        "assembly_fit.cavity_margin",
        ASSEMBLY_FIT,
        "Cavity volume beyond the battery and motor envelope",
        "%",
        "cavity_margin_min_percent",
        lambda r: Limit(minimum=r.cavity_margin_min_percent),
    ),
    RuleDef(
        "assembly_fit.cavity_inside_body",
        ASSEMBLY_FIT,
        "The battery and motor cavity lies inside the handle body",
    ),
    RuleDef(
        "sealing_ipx7.groove_present",
        SEALING_IPX7,
        "An O-ring groove exists at the water-ingress boundary",
    ),
    RuleDef(
        "sealing_ipx7.oring_squeeze",
        SEALING_IPX7,
        "O-ring squeeze, joint clearance included",
        "%",
        "oring_squeeze_percent",
        lambda r: _range(r.oring_squeeze_percent),
    ),
    RuleDef(
        "sealing_ipx7.groove_fill",
        SEALING_IPX7,
        "Share of the gap's cross-section filled by the O-ring",
        "%",
        "oring_groove_fill_max_percent",
        lambda r: Limit(maximum=r.oring_groove_fill_max_percent),
    ),
    RuleDef(
        "regression.max_deviation",
        REGRESSION,
        "Largest deviation of a key metric from the last validated version",
        "%",
        "regression_deviation_threshold_percent",
        # Never called while the threshold is null (the gate handles that case).
        lambda r: Limit(maximum=r.regression_deviation_threshold_percent),
    ),
)
RULES: dict[str, RuleDef] = {d.rule: d for d in _DEFS}


# ------------------------------------------------------------------ reading data


def dig(data: Any, path: str) -> Any:
    """The value at a dotted path, None if any step is absent."""
    for key in path.split("."):
        data = data.get(key) if isinstance(data, dict) else None
    return data


def as_number(value: Any) -> float | None:
    """The value if it is a finite number (a bool is not), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:  # an int too large for a float
        return None


# ------------------------------------------------------------------- formatting


def fmt(value: float) -> str:
    """Two decimals when that is exact, else six significant digits."""
    return f"{value:.2f}" if abs(value - round(value, 2)) < 1e-9 else f"{value:.6g}"


def _with_unit(text: str, unit: str | None) -> str:
    return f"{text} {unit}" if unit else text


def compare_text(value: float, limit: Limit, unit: str | None) -> str:
    """'0.80 mm < minimum 1.00 mm' and the like."""

    def side(op: str, word: str, bound: float) -> str:
        v, b = fmt(value), fmt(bound)
        if op in "<>" and float(v) == float(b):
            v = repr(value)  # never print "1.00 < minimum 1.00"
        return f"{_with_unit(v, unit)} {op} {word} {_with_unit(b, unit)}"

    if limit.below(value):
        return side("<", "minimum", limit.minimum)  # type: ignore[arg-type]
    if limit.above(value):
        return side(">", "maximum", limit.maximum)  # type: ignore[arg-type]
    if limit.minimum is not None and limit.maximum is not None:
        return (
            f"{_with_unit(fmt(value), unit)} within {fmt(limit.minimum)} to "
            f"{_with_unit(fmt(limit.maximum), unit)}"
        )
    if limit.minimum is not None:
        return side(">=", "minimum", limit.minimum)
    return side("<=", "maximum", limit.maximum)  # type: ignore[arg-type]


# --------------------------------------------------------------- building results


def result(
    rule: str,
    status: RuleStatus,
    measured: float | bool | None,
    threshold: Any,
    text: str,
    *,
    suffix: str = "",
    note: str = "",
    details: dict[str, Any] | None = None,
) -> RuleResult:
    """A RuleResult whose message starts with the rule id."""
    d = RULES[rule]
    rule_id = f"{rule}.{suffix}" if suffix else rule
    return RuleResult(
        gate=d.gate,
        gate_order=GATE_ORDER[d.gate],
        rule=rule_id,
        description=f"{d.description} ({suffix})" if suffix else d.description,
        status=status,
        measured_value=measured,
        unit=d.unit,
        threshold=threshold,
        message=f"{rule_id}: {text}" + (f" ({note})" if note else ""),
        details=details or {},
    )


def threshold_of(rule: str, rules: Rules) -> Any:
    limit = RULES[rule].limit
    return None if limit is None else limit(rules).threshold


def missing(rule: str, what: str, threshold: Any, **kw: Any) -> RuleResult:
    """The measurement is not in the stored data: flag it, never pass it."""
    return result(
        rule, RuleStatus.flagged, None, threshold, f"not measured: {what} is missing", **kw
    )


def check_number(rule: str, value: Any, source: str, rules: Rules, **kw: Any) -> RuleResult:
    """Compare a number with the rule's limit from rules.yaml."""
    limit_of = RULES[rule].limit
    assert limit_of is not None
    limit = limit_of(rules)
    number = as_number(value)
    if number is None:
        return missing(rule, source, limit.threshold, **kw)
    status = RuleStatus.passed if limit.allows(number) else RuleStatus.failed
    text = f"measured {compare_text(number, limit, RULES[rule].unit)}"
    return result(rule, status, number, limit.threshold, text, **kw)


def check_equals(
    rule: str, value: float | bool, expected: float | bool, **kw: Any
) -> RuleResult:
    """Compare with a fixed expectation (a bool or a count)."""

    def show(v: float | bool) -> str:
        return str(v).lower() if isinstance(v, bool) else _with_unit(f"{v:g}", RULES[rule].unit)

    ok = value == expected
    text = f"measured {show(value)}, {'as required' if ok else f'required {show(expected)}'}"
    return result(
        rule,
        RuleStatus.passed if ok else RuleStatus.failed,
        value,
        {"equals": expected},
        text,
        **kw,
    )
