from __future__ import annotations

import math
from dataclasses import dataclass

import cadquery as cq

from cad_mcp.spec import DesignSpec, InfeasibleSpecError

Z_AXIS = cq.Vector(0, 0, 1)

# Shared volume below which two solids count as merely touching.
OVERLAP_TOL_MM3 = 1e-3


@dataclass(frozen=True)
class HeadFrame:
    """Where the boss starts and which way it points (tilted about the X axis)."""

    origin: cq.Vector
    axis: cq.Vector

    def at(self, distance: float) -> cq.Vector:
        return self.origin + self.axis * distance


def head_frame(spec: DesignSpec) -> HeadFrame:
    a = math.radians(spec.neck.head_angle_deg)
    return HeadFrame(
        origin=cq.Vector(0, 0, spec.handle.length_mm + spec.neck.length_mm),
        axis=cq.Vector(0, -math.sin(a), math.cos(a)),
    )


def frustum(bottom_radius: float, top_radius: float, bottom_z: float, top_z: float) -> cq.Solid:
    """A cone segment on the Z axis.

    Built as a true cone or cylinder. Revolving a profile would turn a nearly cylindrical cone
    into a generic surface, which the measurements could not recognise."""
    base, height = cq.Vector(0, 0, bottom_z), top_z - bottom_z
    if abs(bottom_radius - top_radius) < 1e-6:
        return cq.Solid.makeCylinder(bottom_radius, height, base, Z_AXIS)
    return cq.Solid.makeCone(bottom_radius, top_radius, height, base, Z_AXIS)


def cylinder(radius: float, height: float, base: cq.Vector, axis: cq.Vector) -> cq.Solid:
    return cq.Solid.makeCylinder(radius, height, base, axis)


def rounded_boss(radius: float, length: float, frame: HeadFrame) -> cq.Solid:
    """The boss with a hemisphere under it, which fills the wedge between neck and tilted boss.

    Revolved as one solid: fusing a separate hemisphere fails outright when neck, boss and
    hemisphere share one radius, as they do by default."""
    x = cq.Vector(1, 0, 0)
    plane = cq.Plane(origin=frame.origin, xDir=x, normal=x.cross(frame.axis))  # local y = axis
    diagonal = radius * math.sqrt(0.5)
    shape = (
        cq.Workplane(plane)
        .moveTo(0, -radius)
        .threePointArc((diagonal, -diagonal), (radius, 0))
        .lineTo(radius, length)
        .lineTo(0, length)
        .close()
        .revolve(360, (0, 0, 0), (0, 1, 0))
        .val()
    )
    return single_solid(shape, "boss")


def fuse_checked(a: cq.Solid, b: cq.Solid, name: str) -> cq.Solid:
    """Fuse two solids and verify the volume.

    OpenCascade can return a solid that counts as valid although a piece is missing, so
    validity alone proves nothing: |A+B| must equal |A| + |B| - |A common B|."""
    fused = single_solid(a.fuse(b), name)
    expected = a.Volume() + b.Volume() - a.intersect(b).Volume()
    if abs(fused.Volume() - expected) > 1e-4 * expected:
        raise RuntimeError(
            f"{name}: fused volume {fused.Volume():.6g} differs from the expected {expected:.6g}"
        )
    return fused


def single_solid(shape: object, name: str) -> cq.Solid:
    """Every part must come out of the booleans as exactly one valid solid."""
    solids = shape.Solids() if isinstance(shape, cq.Shape) else []
    if len(solids) != 1 or not solids[0].isValid():
        valid = bool(solids) and all(s.isValid() for s in solids)
        raise InfeasibleSpecError(
            f"{name} is infeasible: these dimensions produce {len(solids)} solid(s) "
            f"(valid={valid}); exactly 1 valid solid is required"
        )
    return solids[0]
