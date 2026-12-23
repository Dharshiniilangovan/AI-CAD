from __future__ import annotations

import itertools
import math

import cadquery as cq
import pytest

from cad_mcp.geometry.assembly import ToothbrushModel, build_model
from cad_mcp.geometry.common import head_frame
from cad_mcp.graph import build_features, build_mates
from cad_mcp.metrics import Metrics, measure
from cad_mcp.spec import DesignSpec, InfeasibleSpecError
from cad_mcp.tests.conftest import measured


def test_default_spec_builds_three_valid_solids(default_metrics: Metrics) -> None:
    assert list(default_metrics.parts) == ["handle_body", "end_cap", "brush_head"]
    for part in default_metrics.parts.values():
        assert part.solid_count == 1
        assert part.is_valid
        assert part.volume_mm3 > 0


def test_parts_do_not_overlap(default_model: ToothbrushModel) -> None:
    for a, b in itertools.combinations(default_model.parts.values(), 2):
        assert a.intersect(b).Volume() == pytest.approx(0, abs=1e-6)


def test_total_volume_is_the_sum_of_the_parts(default_metrics: Metrics) -> None:
    assert default_metrics.assembly.total_volume_mm3 == pytest.approx(
        sum(p.volume_mm3 for p in default_metrics.parts.values()), abs=1e-3
    )


@pytest.mark.parametrize("length", [150, 175])
def test_handle_height_matches_length(length: float) -> None:
    assert measured(handle={"length_mm": length}).handle.length_mm == pytest.approx(length, abs=0.01)


def test_handle_body_bbox_includes_neck_and_boss(default_metrics: Metrics) -> None:
    # 150 handle + 30 neck + the tilted boss: 14*cos(10) + 6*sin(10)
    tilt = math.radians(10)
    expected = 180 + 14 * math.cos(tilt) + 6 * math.sin(tilt)
    assert default_metrics.parts["handle_body"].bbox_mm[2] == pytest.approx(expected, abs=0.01)


@pytest.mark.parametrize("diameter", [24, 26, 32])
def test_grip_diameter_is_measured_at_mid_length(diameter: float) -> None:
    metrics = measured(handle={"grip_diameter_mm": diameter})
    assert metrics.handle.grip_diameter_mm == pytest.approx(diameter, abs=0.05)


# 0.01: a nearly cylindrical cone, which OpenCascade can turn into a generic surface.
@pytest.mark.parametrize("draft", [0, 0.01, 0.5, 1.5, 2])
def test_draft_angle_is_measured(draft: float) -> None:
    metrics = measured(handle={"draft_angle_deg": draft})
    assert metrics.handle.measured_draft_angle_deg == pytest.approx(draft, abs=0.001)
    assert metrics.handle.length_mm == pytest.approx(150, abs=0.01)
    assert metrics.handle.min_wall_thickness_mm == pytest.approx(1.6, abs=0.001)


@pytest.mark.parametrize("wall", [0.1, 0.8, 1.6, 3.7])
def test_min_wall_is_the_requested_wall(wall: float) -> None:
    metrics = measured(handle={"wall_thickness_mm": wall})
    assert metrics.handle.min_wall_thickness_mm == pytest.approx(wall, abs=0.001)
    assert metrics.parts["handle_body"].is_valid
    assert metrics.cavity.fits_inside_body


def test_min_wall_is_measured_not_echoed() -> None:
    """The neck can come closer to the cavity than the shell wall; the metric must see it."""
    metrics = measured(
        handle={"end_cap_length_mm": 56.5}, neck={"length_mm": 1, "diameter_mm": 12}
    )
    assert metrics.handle.min_wall_thickness_mm < 1


def test_cavity_metrics(default_metrics: Metrics) -> None:
    cavity = default_metrics.cavity
    assert cavity.cavity_diameter_mm == pytest.approx(17)
    assert cavity.cavity_length_mm == pytest.approx(93)
    assert cavity.margin_percent == pytest.approx((8.5**2 * 93) / (8**2 * 90) * 100 - 100, abs=1e-3)
    assert cavity.margin_percent == pytest.approx(16.65, abs=0.01)
    assert cavity.fits_inside_body
    assert cavity.hollow_volume_mm3 > cavity.cavity_volume_mm3
    assert cavity.method["cavity_volume_mm3"] == "measured"
    assert cavity.method["envelope_volume_mm3"] == "analytic"


@pytest.mark.parametrize("angle", [-30, 0, 10, 45])
def test_head_angle_is_measured_from_the_socket_axis(angle: float) -> None:
    metrics = measured(neck={"head_angle_deg": angle})
    assert metrics.head.head_angle_deg == pytest.approx(angle, abs=1e-3)
    assert all(p.is_valid and p.solid_count == 1 for p in metrics.parts.values())
    assert metrics.coupling.diametral_clearance_mm == pytest.approx(0.2)


@pytest.mark.parametrize("angle", [0, 10, -25])
def test_boss_shorter_than_its_radius_keeps_a_flat_tip(angle: float) -> None:
    """The rounded joint under the boss must not stick out of its tip."""
    spec = DesignSpec(
        neck={"boss_length_mm": 8, "boss_diameter_mm": 30, "head_angle_deg": angle},
        head_coupling={"socket_depth_mm": 6},
    )
    body = build_model(spec).handle.body
    frame = head_frame(spec)
    beyond_tip = cq.Solid.makeCylinder(60, 60, frame.at(8), frame.axis)
    assert body.intersect(beyond_tip).Volume() == pytest.approx(0, abs=1e-6)


@pytest.mark.parametrize("draft", [0, 0.01, 1.5])
@pytest.mark.parametrize("angle", [-30, 0, 10, 45])
@pytest.mark.parametrize("neck_diameter", [10, 12, 16])
def test_handle_body_volume_is_complete(draft: float, angle: float, neck_diameter: float) -> None:
    """Coincident radii once made the kernel drop whole pieces; compare with arithmetic."""
    spec = DesignSpec(
        handle={"draft_angle_deg": draft}, neck={"head_angle_deg": angle, "diameter_mm": neck_diameter}
    )

    def cone(r1: float, r2: float, height: float) -> float:
        return math.pi * height / 3 * (r1 * r1 + r1 * r2 + r2 * r2)

    h, boss_r, socket_r = spec.handle, 6.0, 2.6
    top = h.outer_radius(150)
    neck = cone(top, neck_diameter / 2, 30)
    removed = (
        cone(h.seat_radius, h.seat_radius, 12)
        + cone(h.seat_radius, h.inner_radius(105), 93)
        + math.pi * socket_r**2 * 12
        + math.pi * ((socket_r + 1.2) ** 2 - socket_r**2) * 2
    )
    least = cone(h.outer_radius(0), top, 150) + neck - removed
    boss = math.pi * boss_r**2 * 14
    hemisphere = 2 / 3 * math.pi * boss_r**3
    volume = build_model(spec).handle.body.Volume()
    if angle == 0:
        # The hemisphere only adds what sticks out of the neck.
        assert least + boss - 1e-3 <= volume <= least + boss + hemisphere
    else:
        assert least + boss / 2 < volume < least + boss + hemisphere


def test_brush_head_overlapping_the_handle_is_infeasible() -> None:
    spec = DesignSpec(
        neck={"head_angle_deg": 85, "diameter_mm": 40, "boss_length_mm": 5},
        head_coupling={"socket_depth_mm": 4},
    )
    with pytest.raises(InfeasibleSpecError, match="neck.head_angle_deg=85 is infeasible"):
        build_model(spec)


def test_coupling_metrics() -> None:
    coupling = measured(
        head_coupling={"stem_diameter_mm": 4.5, "socket_clearance_mm": 0.3}
    ).coupling
    assert coupling.stem_diameter_mm == pytest.approx(4.5)
    assert coupling.socket_diameter_mm == pytest.approx(4.8)
    assert coupling.diametral_clearance_mm == pytest.approx(0.3)


@pytest.mark.parametrize(
    ("seal", "expected"),
    [
        ({}, {"end_cap_joint": True, "coupling_shaft": True}),
        ({"groove_at_end_cap": False}, {"end_cap_joint": False, "coupling_shaft": True}),
        ({"groove_at_coupling": False}, {"end_cap_joint": True, "coupling_shaft": False}),
        ({"ipx7_required": False}, {}),
    ],
)
def test_grooves_follow_the_seal_flags(seal: dict, expected: dict[str, bool]) -> None:
    model = build_model(DesignSpec(seal=seal))
    metrics = measure(model)
    boundaries = metrics.seal.water_ingress_boundaries
    assert {b.name: b.groove_present for b in boundaries} == expected
    for b in boundaries:
        if b.groove_present:
            assert b.groove_width_mm == pytest.approx(2.0)
            assert b.groove_depth_mm == pytest.approx(1.2)
        else:
            assert b.groove_width_mm is None and b.groove_depth_mm is None

    grooves = sum(expected.values())
    assert len(metrics.undercuts) == grooves
    assert all(u.justified and u.reason == "o-ring seal groove" for u in metrics.undercuts)
    features = build_features(model, metrics)
    assert sum(f.type == "seal_groove" for f in features) == grooves
    assert sum(m.kind == "seal" for m in build_mates(model, metrics)) == grooves


def test_mates_and_features(default_model: ToothbrushModel, default_metrics: Metrics) -> None:
    mates = {(m.a, m.b): m for m in build_mates(default_model, default_metrics)}
    assert len(mates) == 4
    shaft = mates["brush_head.stem", "handle_body.socket"]
    assert (shaft.kind, shaft.clearance_mm) == ("insert", pytest.approx(0.2))
    spigot = mates["end_cap.spigot", "handle_body.cavity_opening"]
    assert (spigot.kind, spigot.clearance_mm) == ("insert", pytest.approx(0.2))
    assert {f.type for f in build_features(default_model, default_metrics)} == {
        "handle",
        "neck",
        "boss",
        "socket",
        "cavity",
        "end_cap",
        "brush_head",
        "seal_groove",
    }


def test_identical_specs_give_identical_metrics(default_metrics: Metrics) -> None:
    assert measure(build_model(DesignSpec())).model_dump() == default_metrics.model_dump()
