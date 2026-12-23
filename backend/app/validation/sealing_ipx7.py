"""Gate 5: an O-ring groove at every water-ingress boundary, sized to squeeze the ring.

A geometric proxy only. Every message says so: real IPX7 needs a physical immersion test."""
from __future__ import annotations

import math
from typing import Any

from app.validation.limits import (
    as_number,
    check_equals,
    check_number,
    dig,
    missing,
    result,
    threshold_of,
)
from app.validation.types import RuleResult, RuleStatus, ValidationInput

# Every boundary of this product, and the endpoint its seal mate has in the stored mates.
BOUNDARIES = {
    "end_cap_joint": "end_cap.o_ring_groove",
    "coupling_shaft": "handle_body.shaft_seal_groove",
}
PRESENT = "sealing_ipx7.groove_present"
SQUEEZE = "sealing_ipx7.oring_squeeze"
FILL = "sealing_ipx7.groove_fill"

PROXY_NOTE = "geometric proxy only; real IPX7 needs a physical immersion test"


def evaluate(inp: ValidationInput) -> list[RuleResult]:
    stored = dig(inp.metrics, "seal.water_ingress_boundaries")
    by_name = {
        b["name"]: b
        for b in (stored if isinstance(stored, list) else [])
        if isinstance(b, dict) and isinstance(b.get("name"), str)
    }
    names = [*BOUNDARIES, *(n for n in by_name if n not in BOUNDARIES)]
    if dig(inp.spec, "seal.ipx7_required") is False:
        return [_not_requested(inp, rule, n) for n in names for rule in (PRESENT, SQUEEZE, FILL)]
    return [r for n in names for r in _boundary(inp, n, by_name.get(n))]


def _threshold(inp: ValidationInput, rule: str) -> Any:
    return {"equals": True} if rule == PRESENT else threshold_of(rule, inp.rules)


def _not_requested(inp: ValidationInput, rule: str, name: str) -> RuleResult:
    return result(
        rule,
        RuleStatus.flagged,
        None,
        _threshold(inp, rule),
        "sealing not requested, not checked",
        suffix=name,
        note=f"spec.seal.ipx7_required is false; {PROXY_NOTE}",
    )


def _seal_clearance(mates: list[Any], name: str) -> float | None:
    """Diametral clearance of the joint the seal closes, as measured by cad-mcp."""
    endpoint = BOUNDARIES.get(name)
    for m in mates:
        if isinstance(m, dict) and m.get("kind") == "seal" and endpoint in (m.get("a"), m.get("b")):
            return as_number(m.get("clearance_mm"))
    return None


def _boundary(inp: ValidationInput, name: str, stored: dict[str, Any] | None) -> list[RuleResult]:
    kw: dict[str, Any] = {"suffix": name, "note": PROXY_NOTE}
    where = f"metrics.seal.water_ingress_boundaries[{name}]"
    present = dig(stored, "groove_present")
    if not isinstance(present, bool):
        first = missing(PRESENT, f"{where}.groove_present", _threshold(inp, PRESENT), **kw)
    else:
        first = check_equals(PRESENT, present, True, **kw)

    ring = as_number(dig(inp.spec, "seal.o_ring_cross_section_mm"))
    depth = as_number(dig(stored, "groove_depth_mm"))
    width = as_number(dig(stored, "groove_width_mm"))
    clearance = _seal_clearance(inp.mates, name)
    needed = {
        "spec.seal.o_ring_cross_section_mm": ring,
        f"{where}.groove_depth_mm": depth,
        f"{where}.groove_width_mm": width,
        f"clearance_mm of the seal mate at {name}": clearance,
    }
    absent = [what for what, v in needed.items() if v is None]
    if present is False:
        absent = ["the groove"]
    if absent:
        what = ", ".join(absent)
        return [first, *(missing(r, what, _threshold(inp, r), **kw) for r in (SQUEEZE, FILL))]
    assert ring is not None and depth is not None and width is not None and clearance is not None

    # The ring sits between the groove floor and the opposite wall. With the parts centred, half
    # of the diametral clearance adds to the groove depth.
    gap = depth + clearance / 2
    if ring <= 0 or gap <= 0 or width <= 0:
        what = f"a usable ring and gap (ring {ring:g}, gap {gap:g}, width {width:g} mm)"
        return [first, *(missing(r, what, _threshold(inp, r), **kw) for r in (SQUEEZE, FILL))]
    details = {
        "o_ring_cross_section_mm": ring,
        "groove_depth_mm": depth,
        "groove_width_mm": width,
        "diametral_clearance_mm": clearance,
        "gap_mm": round(gap, 6),
    }
    squeeze = round((ring - gap) / ring * 100, 6)
    off_centre = round((ring - depth - clearance) / ring * 100, 6)
    fill = round(math.pi / 4 * ring**2 / (width * gap) * 100, 6)
    return [
        first,
        check_number(
            SQUEEZE,
            squeeze,
            "squeeze",
            inp.rules,
            # Recorded, not gated: the parts pushed fully to one side, on the loose side.
            details={**details, "worst_case_off_centre_squeeze_percent": off_centre},
            **kw,
        ),
        check_number(FILL, fill, "fill", inp.rules, details=details, **kw),
    ]
