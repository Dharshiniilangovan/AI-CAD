from __future__ import annotations

import cadquery as cq

from cad_mcp.geometry.common import Z_AXIS, cylinder, single_solid
from cad_mcp.spec import DesignSpec


def build_end_cap(spec: DesignSpec) -> cq.Solid:
    """A solid plug, flush with z=0, with an optional O-ring groove around its middle."""
    h, s = spec.handle, spec.seal
    plug = cylinder(h.plug_radius, h.end_cap_length_mm, cq.Vector(0, 0, 0), Z_AXIS)
    if not s.builds_end_cap_groove:
        return single_solid(plug, "end_cap")
    base = cq.Vector(0, 0, (h.end_cap_length_mm - s.groove_width_mm) / 2)
    # Wider than the plug so the cut never shares the plug's own surface.
    ring = cylinder(h.plug_radius + 1, s.groove_width_mm, base, Z_AXIS).cut(
        cylinder(h.plug_radius - s.groove_depth_mm, s.groove_width_mm, base, Z_AXIS)
    )
    return single_solid(plug.cut(ring), "end_cap")
