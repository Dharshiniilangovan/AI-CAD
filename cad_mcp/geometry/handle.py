from __future__ import annotations

from dataclasses import dataclass

import cadquery as cq

from cad_mcp.geometry.common import (
    cylinder,
    frustum,
    fuse_checked,
    head_frame,
    rounded_boss,
    single_solid,
)
from cad_mcp.spec import DesignSpec


@dataclass(frozen=True)
class HandleGeometry:
    body: cq.Solid
    # The void above the end cap.
    hollow: cq.Solid
    # The space reserved for battery + motor; must fit inside the hollow.
    cavity: cq.Solid


def build_handle(spec: DesignSpec) -> HandleGeometry:
    """Outer cone + neck taper + tilted boss, then hollow, socket and shaft groove removed.

    The booleans deliberately do not merge co-surface faces (no `clean`), so the handle's
    outer face always ends exactly at handle.length_mm and can be measured."""
    h, n, c, s = spec.handle, spec.neck, spec.head_coupling, spec.seal
    frame = head_frame(spec)
    neck_top = h.length_mm + n.length_mm

    top_radius = h.outer_radius(h.length_mm)
    cone = frustum(h.outer_radius(0), top_radius, 0, h.length_mm)
    neck = frustum(top_radius, n.diameter_mm / 2, h.length_mm, neck_top)
    boss = rounded_boss(n.boss_diameter_mm / 2, n.boss_length_mm, frame)

    seat_z, top_z = spec.cavity_bottom_z, spec.cavity_top_z
    seat = frustum(h.seat_radius, h.seat_radius, 0, seat_z)
    hollow = frustum(h.seat_radius, h.inner_radius(top_z), seat_z, top_z)
    socket_floor = n.boss_length_mm - c.socket_depth_mm
    cuts = [
        seat,
        hollow,
        cylinder(c.socket_radius, c.socket_depth_mm, frame.at(socket_floor), frame.axis),
    ]
    if s.builds_coupling_groove:
        start = socket_floor + (c.socket_depth_mm - s.groove_width_mm) / 2
        cuts.append(
            cylinder(
                c.socket_radius + s.groove_depth_mm, s.groove_width_mm, frame.at(start), frame.axis
            )
        )

    outer = fuse_checked(fuse_checked(cone, neck, "handle and neck"), boss, "handle and boss")
    body = outer.cut(*cuts)
    cavity = cylinder(
        spec.cavity.radius, spec.cavity.length_mm, cq.Vector(0, 0, seat_z), cq.Vector(0, 0, 1)
    )
    return HandleGeometry(body=single_solid(body, "handle_body"), hollow=hollow, cavity=cavity)
