from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from cad_mcp.spec import DesignSpec, readable_validation_error


def error_for(**sections: Any) -> str:
    with pytest.raises(ValidationError) as caught:
        DesignSpec(**sections)
    return readable_validation_error(caught.value)


def test_defaults_match_the_agreed_spec() -> None:
    assert DesignSpec().model_dump() == {
        "handle": {
            "length_mm": 150,
            "grip_diameter_mm": 26,
            "draft_angle_deg": 1.5,
            "wall_thickness_mm": 1.6,
            "end_cap_length_mm": 12,
        },
        "neck": {
            "length_mm": 30,
            "diameter_mm": 12,
            "head_angle_deg": 10,
            "boss_length_mm": 14,
            "boss_diameter_mm": 12,
        },
        "head_coupling": {
            "stem_diameter_mm": 5.0,
            "socket_clearance_mm": 0.2,
            "socket_depth_mm": 12,
        },
        "brush_head": {"length_mm": 28, "width_mm": 12, "thickness_mm": 8, "stem_length_mm": 12},
        "cavity": {
            "envelope_diameter_mm": 16,
            "envelope_length_mm": 90,
            "radial_clearance_mm": 0.5,
            "axial_clearance_mm": 3.0,
        },
        "seal": {
            "ipx7_required": True,
            "groove_at_end_cap": True,
            "groove_at_coupling": True,
            "o_ring_cross_section_mm": 1.5,
            "groove_width_mm": 2.0,
            "groove_depth_mm": 1.2,
        },
    }


def test_wall_too_thick_names_field_value_and_limit() -> None:
    assert error_for(handle={"wall_thickness_mm": 20}) == (
        "handle.wall_thickness_mm=20 is infeasible: cavity radius 8.5 + wall must be <= outer "
        "radius 12.21 at the narrowest point (z=105), so the wall can be at most 3.71"
    )


@pytest.mark.parametrize(
    ("sections", "field", "limit"),
    [
        ({"head_coupling": {"socket_depth_mm": 14}}, "head_coupling.socket_depth_mm=14", "14"),
        ({"seal": {"groove_depth_mm": 3.4}}, "seal.groove_depth_mm=3.4", "socket 3.4"),
        ({"seal": {"groove_width_mm": 12}}, "seal.groove_width_mm=12", "end cap length 12"),
        ({"handle": {"grip_diameter_mm": 18}}, "handle.grip_diameter_mm=18", "radius 8.21"),
        ({"handle": {"draft_angle_deg": 12}}, "handle.draft_angle_deg=12", "< 9.83"),
        ({"handle": {"end_cap_length_mm": 150}}, "handle.end_cap_length_mm=150", "150"),
        ({"cavity": {"envelope_length_mm": 135}}, "cavity.envelope_length_mm=135", "150"),
        ({"head_coupling": {"stem_diameter_mm": 11.9}}, "stem_diameter_mm=11.9", "12"),
        ({"handle": {"length_mm": 0}}, "handle.length_mm=0", "> 0"),
        ({"handle": {"wall_thickness_mm": -1}}, "handle.wall_thickness_mm=-1", "> 0"),
        ({"handle": {"length_mm": float("inf")}}, "handle.length_mm=inf", "finite"),
        ({"cavity": {"radial_clearance_mm": -0.1}}, "cavity.radial_clearance_mm=-0.1", ">= 0"),
        ({"neck": {"head_angle_deg": 90}}, "neck.head_angle_deg=90", "< 90"),
        ({"handle": {"draft_angle_deg": -1}}, "handle.draft_angle_deg=-1", ">= 0"),
    ],
)
def test_infeasible_input_names_field_value_and_limit(
    sections: dict[str, Any], field: str, limit: str
) -> None:
    message = error_for(**sections)
    assert field in message
    assert limit in message.split("infeasible:")[1]


def test_unknown_fields_are_rejected() -> None:
    assert "handle.colour" in error_for(handle={"colour": "red"})


def test_groove_limits_only_apply_to_grooves_that_are_built() -> None:
    DesignSpec(seal={"groove_depth_mm": 3.4, "groove_at_coupling": False})
    DesignSpec(seal={"groove_depth_mm": 50, "ipx7_required": False})


def test_design_rules_are_not_enforced() -> None:
    DesignSpec(
        handle={"wall_thickness_mm": 0.1, "draft_angle_deg": 0, "grip_diameter_mm": 80},
        head_coupling={"socket_clearance_mm": 0},
        cavity={"radial_clearance_mm": 0, "axial_clearance_mm": 0},
    )


def test_spec_hash_depends_only_on_the_values() -> None:
    assert DesignSpec().sha256() == DesignSpec(handle={"length_mm": 150.0}).sha256()
    assert DesignSpec().sha256() != DesignSpec(handle={"length_mm": 151}).sha256()
