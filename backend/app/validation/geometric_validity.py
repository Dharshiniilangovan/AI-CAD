"""Gate 1: the parts are valid solids, and both exported files read back as the same model."""
from __future__ import annotations

from typing import Any

from app.validation.limits import as_number, check_equals, check_number, dig, missing
from app.validation.types import RuleResult, ValidationInput

PARTS = ("handle_body", "end_cap", "brush_head")


def evaluate(inp: ValidationInput) -> list[RuleResult]:
    stored = dig(inp.metrics, "parts")
    parts: dict[str, Any] = stored if isinstance(stored, dict) else {}
    names = [*PARTS, *(p for p in parts if p not in PARTS)]
    results = [_brep_valid(parts, names), _solids_per_part(parts, names)]
    for kind in ("step", "iges"):
        results += _roundtrip(inp, kind, len(names))
    return results


def _brep_valid(parts: dict[str, Any], names: list[str]) -> RuleResult:
    rule = "geometric_validity.brep_valid"
    valid = {n: dig(parts.get(n), "is_valid") for n in names}
    invalid = [n for n in names if valid[n] is False]
    if invalid:
        return check_equals(
            rule, False, True, note=f"invalid: {', '.join(invalid)}", details={"parts": valid}
        )
    absent = [n for n in names if not isinstance(valid[n], bool)]
    if absent:
        what = ", ".join(f"metrics.parts.{n}.is_valid" for n in absent)
        return missing(rule, what, {"equals": True}, details={"parts": valid})
    return check_equals(rule, True, True, details={"parts": valid})


def _solids_per_part(parts: dict[str, Any], names: list[str]) -> RuleResult:
    """The measured value is the count of the part furthest from one solid."""
    rule = "geometric_validity.solids_per_part"
    counts = {n: as_number(dig(parts.get(n), "solid_count")) for n in names}
    known = {n: c for n, c in counts.items() if c is not None}
    wrong = [n for n, c in known.items() if c != 1]
    if wrong:
        worst = max(wrong, key=lambda n: abs(known[n] - 1))
        note = ", ".join(f"{n} has {known[n]:g}" for n in wrong)
        return check_equals(rule, known[worst], 1, note=note, details={"parts": counts})
    absent = [n for n in names if n not in known]
    if absent:
        what = ", ".join(f"metrics.parts.{n}.solid_count" for n in absent)
        return missing(rule, what, {"equals": 1}, details={"parts": counts})
    return check_equals(rule, 1, 1, details={"parts": counts})


def _roundtrip(inp: ValidationInput, kind: str, expected: int) -> list[RuleResult]:
    stored = dig(inp.roundtrip, kind)
    details = {"roundtrip": stored}
    solids_rule = f"geometric_validity.{kind}_solids"
    solids = as_number(dig(stored, "solids"))
    return [
        missing(solids_rule, f"roundtrip.{kind}.solids", {"equals": expected}, details=details)
        if solids is None
        else check_equals(solids_rule, solids, expected, details=details),
        check_number(
            f"geometric_validity.{kind}_volume_error",
            dig(stored, "volume_error_percent"),
            f"roundtrip.{kind}.volume_error_percent",
            inp.rules,
            details=details,
        ),
    ]
