"""Measurements taken from the finished solids, not echoed from the spec.

Each section carries a `method` map: "measured" = read off the B-rep (volumes, sections,
distances, surface axes and radii), "analytic" = computed from spec numbers, or derived from at
least one such number. No value is judged here; rule checks belong to a later module.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

import cadquery as cq
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepExtrema import BRepExtrema_DistShapeShape
from pydantic import BaseModel

from cad_mcp.geometry.assembly import ToothbrushModel
from cad_mcp.geometry.common import OVERLAP_TOL_MM3

Method = Literal["measured", "analytic"]

DECIMALS = 4
LENGTH_TOL = 1e-4

O_RING_REASON = "o-ring seal groove"


class PartMetrics(BaseModel):
    volume_mm3: float
    bbox_mm: list[float]
    solid_count: int
    is_valid: bool
    method: dict[str, Method]


class AssemblyMetrics(BaseModel):
    total_volume_mm3: float
    overall_bbox_mm: list[float]
    method: dict[str, Method]


class HandleMetrics(BaseModel):
    length_mm: float
    grip_diameter_mm: float
    measured_draft_angle_deg: float
    min_wall_thickness_mm: float
    # The lowest point where that minimum occurs (an offset shell has it along its length).
    min_wall_at_z_mm: float
    method: dict[str, Method]


class CavityMetrics(BaseModel):
    cavity_diameter_mm: float
    cavity_length_mm: float
    cavity_volume_mm3: float
    envelope_volume_mm3: float
    margin_percent: float
    fits_inside_body: bool
    # The actual void above the end cap; larger than the reserved cavity.
    hollow_volume_mm3: float
    method: dict[str, Method]


class CouplingMetrics(BaseModel):
    stem_diameter_mm: float
    socket_diameter_mm: float
    diametral_clearance_mm: float
    method: dict[str, Method]


class HeadMetrics(BaseModel):
    head_angle_deg: float
    method: dict[str, Method]


class WaterIngressBoundary(BaseModel):
    name: Literal["end_cap_joint", "coupling_shaft"]
    groove_present: bool
    groove_width_mm: float | None
    groove_depth_mm: float | None


class SealMetrics(BaseModel):
    water_ingress_boundaries: list[WaterIngressBoundary]
    method: dict[str, Method]


class Undercut(BaseModel):
    feature: str
    justified: bool
    reason: str


class Metrics(BaseModel):
    parts: dict[str, PartMetrics]
    assembly: AssemblyMetrics
    handle: HandleMetrics
    cavity: CavityMetrics
    coupling: CouplingMetrics
    head: HeadMetrics
    seal: SealMetrics
    undercuts: list[Undercut]


def _r(value: float) -> float:
    """Rounded so identical specs always compare equal; `+ 0.0` turns -0.0 into 0.0."""
    return round(value, DECIMALS) + 0.0


def _measured(*names: str) -> dict[str, Method]:
    return {name: "measured" for name in names}


# --- reading the B-rep --------------------------------------------------------------------


@dataclass(frozen=True)
class _RoundFace:
    """A cylindrical or conical face, with what is needed to recognise it."""

    face: cq.Face
    kind: str  # "CYLINDER" | "CONE"
    axis_point: cq.Vector
    axis: cq.Vector
    internal: bool  # its outward normal points at its own axis: a hole, not a boss
    radius: float  # at the middle of the face
    width: float  # extent along the surface's own axis direction
    mid_z: float

    def coaxial_with(self, point: cq.Vector, direction: cq.Vector) -> bool:
        return (
            self.axis.cross(direction).Length < 1e-6
            and (self.axis_point - point).cross(direction).Length < LENGTH_TOL
        )


def _round_faces(solid: cq.Solid) -> list[_RoundFace]:
    found: list[_RoundFace] = []
    for face in solid.Faces():
        kind = face.geomType()
        if kind not in ("CYLINDER", "CONE"):
            continue
        surface = BRepAdaptor_Surface(face.wrapped)
        axis = (surface.Cylinder() if kind == "CYLINDER" else surface.Cone()).Axis()
        origin = cq.Vector(axis.Location())
        direction = cq.Vector(axis.Direction())
        v0, v1 = surface.FirstVParameter(), surface.LastVParameter()
        normal, point = face.normalAt(
            (surface.FirstUParameter() + surface.LastUParameter()) / 2, (v0 + v1) / 2
        )
        offset = point - origin
        radial = offset - direction * offset.dot(direction)
        half_angle = 0.0 if kind == "CYLINDER" else surface.Cone().SemiAngle()
        found.append(
            _RoundFace(
                face=face,
                kind=kind,
                axis_point=origin,
                axis=direction,
                internal=normal.dot(radial) < 0,
                radius=radial.Length,
                width=abs(v1 - v0) * math.cos(half_angle),
                mid_z=point.z,
            )
        )
    return found


def _distance(a: cq.Shape, b: cq.Shape) -> tuple[float, float]:
    """Shortest distance between two shapes and the lowest z (on `a`) where it occurs."""
    extrema = BRepExtrema_DistShapeShape(a.wrapped, b.wrapped)
    if not extrema.IsDone() or extrema.NbSolution() == 0:
        raise RuntimeError("distance measurement failed")
    zs = [extrema.PointOnShape1(i).Z() for i in range(1, extrema.NbSolution() + 1)]
    return extrema.Value(), min(zs)


def _outer_radius_at(body: cq.Solid, z: float) -> float:
    """Cut the body with a horizontal plane and read the radius of the section's outline.

    Points on the edges are used instead of circle radii, because OpenCascade returns the
    section of a nearly cylindrical cone as splines."""
    size = 4 * max(body.BoundingBox().DiagonalLength, 1.0)
    plane = cq.Face.makePlane(size, size, cq.Vector(0, 0, z), cq.Vector(0, 0, 1))
    samples = [i / 8 for i in range(8)]
    points = [p for e in body.intersect(plane).Edges() for p in e.positions(samples)]
    if not points:
        raise RuntimeError(f"no section at z={z:g}")
    return max(math.hypot(p.x, p.y) for p in points)


# --- sections -----------------------------------------------------------------------------


def _bbox(shape: cq.Shape) -> list[float]:
    box = shape.BoundingBox()
    return [_r(box.xlen), _r(box.ylen), _r(box.zlen)]


def part_metrics(solid: cq.Solid) -> PartMetrics:
    return PartMetrics(
        volume_mm3=_r(solid.Volume()),
        bbox_mm=_bbox(solid),
        solid_count=len(solid.Solids()),
        is_valid=solid.isValid(),
        method=_measured("volume_mm3", "bbox_mm", "solid_count", "is_valid"),
    )


def _assembly_metrics(model: ToothbrushModel) -> AssemblyMetrics:
    return AssemblyMetrics(
        total_volume_mm3=_r(model.total_volume),
        overall_bbox_mm=_bbox(model.compound),
        method=_measured("total_volume_mm3", "overall_bbox_mm"),
    )


class _BodyFaces:
    """The handle body's faces sorted by role."""

    def __init__(self, model: ToothbrushModel) -> None:
        body = model.handle.body
        origin, z_axis = cq.Vector(0, 0, 0), cq.Vector(0, 0, 1)
        top = model.spec.cavity_top_z
        faces = _round_faces(body)
        outside = [f for f in faces if not f.internal]
        inside = [f for f in faces if f.internal]

        self.hollow = [f for f in inside if f.coaxial_with(origin, z_axis) and f.mid_z < top]
        bores = [f for f in inside if f not in self.hollow]
        socket_radius = min(f.radius for f in bores)
        self.socket = [f for f in bores if f.radius < socket_radius + LENGTH_TOL]
        self.socket_groove = [f for f in bores if f not in self.socket]
        # The handle cone is the outside face that starts at the bottom.
        self.handle = min(outside, key=lambda f: f.face.BoundingBox().zmin)
        if abs(self.handle.face.BoundingBox().zmin) > 0.01 or not self.hollow:
            # Never report a wall measured against the wrong face.
            raise RuntimeError("cannot measure: the handle's outer or hollow face was not found")
        # The end-cap seat is the cylinder at the open end of the hollow.
        self.seat = min(self.hollow, key=lambda f: f.mid_z)
        # Everything a wall can end at: all outside faces, boss and joint sphere included.
        self.exterior = [f.face for f in outside] + [
            f for f in body.Faces() if f.geomType() == "SPHERE"
        ]
        self.hollow_surfaces = [f.face for f in self.hollow] + [
            f
            for f in body.Faces()
            if f.geomType() == "PLANE" and abs(f.Center().z - top) < LENGTH_TOL
        ]


def _handle_metrics(model: ToothbrushModel, faces: _BodyFaces) -> HandleMetrics:
    body, length = model.handle.body, model.spec.handle.length_mm
    wall, wall_z = min(
        _distance(outer, inner) for outer in faces.exterior for inner in faces.hollow_surfaces
    )
    low, high = length * 0.25, length * 0.75
    draft = math.degrees(
        math.atan((_outer_radius_at(body, low) - _outer_radius_at(body, high)) / (high - low))
    )
    return HandleMetrics(
        length_mm=_r(faces.handle.face.BoundingBox().zlen),
        grip_diameter_mm=_r(2 * _outer_radius_at(body, length / 2)),
        measured_draft_angle_deg=_r(draft),
        min_wall_thickness_mm=_r(wall),
        min_wall_at_z_mm=_r(wall_z),
        method=_measured(
            "length_mm",
            "grip_diameter_mm",
            "measured_draft_angle_deg",
            "min_wall_thickness_mm",
            "min_wall_at_z_mm",
        ),
    )


def _cavity_metrics(model: ToothbrushModel) -> CavityMetrics:
    cav, cavity, body = model.spec.cavity, model.handle.cavity, model.handle.body
    side = next(f for f in _round_faces(cavity) if f.kind == "CYLINDER")
    volume = cavity.Volume()
    envelope = math.pi * (cav.envelope_diameter_mm / 2) ** 2 * cav.envelope_length_mm

    box, body_box = cavity.BoundingBox(), body.BoundingBox()
    within = box.zmin > body_box.zmin - LENGTH_TOL and box.zmax < body_box.zmax + LENGTH_TOL
    fits = within and cavity.intersect(body).Volume() < OVERLAP_TOL_MM3

    return CavityMetrics(
        cavity_diameter_mm=_r(2 * side.radius),
        cavity_length_mm=_r(side.width),
        cavity_volume_mm3=_r(volume),
        envelope_volume_mm3=_r(envelope),
        margin_percent=_r((volume - envelope) / envelope * 100),
        fits_inside_body=fits,
        hollow_volume_mm3=_r(model.handle.hollow.Volume()),
        method={
            **_measured(
                "cavity_diameter_mm",
                "cavity_length_mm",
                "cavity_volume_mm3",
                "fits_inside_body",
                "hollow_volume_mm3",
            ),
            "envelope_volume_mm3": "analytic",
            "margin_percent": "analytic",
        },
    )


def _coupling_metrics(model: ToothbrushModel, faces: _BodyFaces) -> CouplingMetrics:
    socket = faces.socket[0]
    # Coaxial with the socket: the plate's rounded corners are cylinders too.
    stem = next(
        f
        for f in _round_faces(model.brush_head)
        if f.kind == "CYLINDER" and f.coaxial_with(socket.axis_point, socket.axis)
    )
    return CouplingMetrics(
        stem_diameter_mm=_r(2 * stem.radius),
        socket_diameter_mm=_r(2 * socket.radius),
        diametral_clearance_mm=_r(2 * (socket.radius - stem.radius)),
        method=_measured("stem_diameter_mm", "socket_diameter_mm", "diametral_clearance_mm"),
    )


def _head_metrics(faces: _BodyFaces) -> HeadMetrics:
    axis = faces.socket[0].axis
    if axis.z < 0:
        axis = axis * -1
    return HeadMetrics(
        head_angle_deg=_r(math.degrees(math.atan2(-axis.y, axis.z))),
        method=_measured("head_angle_deg"),
    )


def _boundary(
    name: Literal["end_cap_joint", "coupling_shaft"], groove: _RoundFace | None, surface: float
) -> WaterIngressBoundary:
    return WaterIngressBoundary(
        name=name,
        groove_present=groove is not None,
        groove_width_mm=None if groove is None else _r(groove.width),
        groove_depth_mm=None if groove is None else _r(abs(groove.radius - surface)),
    )


def _plug_faces(model: ToothbrushModel) -> tuple[float, _RoundFace | None]:
    """Radius of the end-cap plug and, if it has one, the floor of its groove."""
    faces = [f for f in _round_faces(model.end_cap) if f.kind == "CYLINDER"]
    radius = max(f.radius for f in faces)
    return radius, next((f for f in faces if f.radius < radius - LENGTH_TOL / 10), None)


def _seal_metrics(model: ToothbrushModel, faces: _BodyFaces) -> SealMetrics:
    boundaries: list[WaterIngressBoundary] = []
    if model.spec.seal.ipx7_required:
        plug_radius, plug_groove = _plug_faces(model)
        socket_groove = faces.socket_groove[0] if faces.socket_groove else None
        boundaries = [
            _boundary("end_cap_joint", plug_groove, plug_radius),
            _boundary("coupling_shaft", socket_groove, faces.socket[0].radius),
        ]
    return SealMetrics(
        water_ingress_boundaries=boundaries, method=_measured("water_ingress_boundaries")
    )


GROOVE_FEATURES = {
    "end_cap_joint": "end_cap_o_ring_groove",
    "coupling_shaft": "coupling_shaft_seal_groove",
}


def measure(model: ToothbrushModel) -> Metrics:
    faces = _BodyFaces(model)
    seal = _seal_metrics(model, faces)
    return Metrics(
        parts={name: part_metrics(solid) for name, solid in model.parts.items()},
        assembly=_assembly_metrics(model),
        handle=_handle_metrics(model, faces),
        cavity=_cavity_metrics(model),
        coupling=_coupling_metrics(model, faces),
        head=_head_metrics(faces),
        seal=seal,
        undercuts=[
            Undercut(feature=GROOVE_FEATURES[b.name], justified=True, reason=O_RING_REASON)
            for b in seal.water_ingress_boundaries
            if b.groove_present
        ],
    )


def spigot_clearance(model: ToothbrushModel) -> float:
    """Measured diametral clearance between the end-cap plug and its seat."""
    return _r(2 * (_BodyFaces(model).seat.radius - _plug_faces(model)[0]))


def without_method(section: BaseModel) -> dict[str, Any]:
    return section.model_dump(exclude={"method"})
