"""Gate 4: the brush head fits its socket and the battery and motor fit the handle."""
from __future__ import annotations

from app.validation.limits import check_equals, check_number, dig, missing
from app.validation.types import RuleResult, ValidationInput


def evaluate(inp: ValidationInput) -> list[RuleResult]:
    m = inp.metrics
    inside_rule = "assembly_fit.cavity_inside_body"
    inside = dig(m, "cavity.fits_inside_body")
    return [
        check_number(
            "assembly_fit.coupling_clearance",
            dig(m, "coupling.diametral_clearance_mm"),
            "metrics.coupling.diametral_clearance_mm",
            inp.rules,
            details={
                "stem_diameter_mm": dig(m, "coupling.stem_diameter_mm"),
                "socket_diameter_mm": dig(m, "coupling.socket_diameter_mm"),
            },
        ),
        check_number(
            "assembly_fit.cavity_margin",
            dig(m, "cavity.margin_percent"),
            "metrics.cavity.margin_percent",
            inp.rules,
            details={
                "cavity_volume_mm3": dig(m, "cavity.cavity_volume_mm3"),
                "envelope_volume_mm3": dig(m, "cavity.envelope_volume_mm3"),
            },
        ),
        check_equals(inside_rule, inside, True)
        if isinstance(inside, bool)
        else missing(inside_rule, "metrics.cavity.fits_inside_body", {"equals": True}),
    ]
