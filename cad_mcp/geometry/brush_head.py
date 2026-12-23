from __future__ import annotations

import cadquery as cq

from cad_mcp.geometry.common import cylinder, head_frame, single_solid
from cad_mcp.spec import DesignSpec

CORNER_RADIUS_RATIO = 0.4  # of the plate's smaller side


def build_brush_head(spec: DesignSpec) -> cq.Solid:
    """Rounded plate + stem, positioned on the head axis with the stem in the socket.

    The stem goes in as far as it can: until the plate meets the boss, or, if the stem is
    longer than the socket, until it reaches the socket floor."""
    b, c, n = spec.brush_head, spec.head_coupling, spec.neck
    frame = head_frame(spec)
    stand_off = max(b.stem_length_mm - c.socket_depth_mm, 0.0)
    plate_start = n.boss_length_mm + stand_off

    plane = cq.Plane(
        origin=frame.at(plate_start).toTuple(), xDir=(1, 0, 0), normal=frame.axis.toTuple()
    )
    plate = (
        cq.Workplane(plane)
        .rect(b.width_mm, b.thickness_mm)
        .extrude(b.length_mm)
        .edges(cq.selectors.ParallelDirSelector(frame.axis))
        .fillet(CORNER_RADIUS_RATIO * min(b.width_mm, b.thickness_mm))
        .val()
    )
    stem = cylinder(
        c.stem_diameter_mm / 2, b.stem_length_mm, frame.at(plate_start - b.stem_length_mm), frame.axis
    )
    return single_solid(plate.fuse(stem), "brush_head")
