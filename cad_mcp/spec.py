"""The design spec: every dimension an agent can choose, in millimetres and degrees.

Validation here is limited to *geometric feasibility*: can this shape exist at all? Design
rules (minimum wall, draft, ergonomic ranges, clearances, ...) are checked by a later module
against the measured metrics, so e.g. a 0.1 mm wall is accepted.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any, ClassVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

# Fit between the end-cap plug and its seat. Not part of the spec, so it is fixed here.
END_CAP_DIAMETRAL_CLEARANCE_MM = 0.2


class InfeasibleSpecError(ValueError):
    """The requested geometry cannot exist."""


def _num(value: float) -> str:
    return f"{round(value, 2):g}"


def _infeasible(field: str, value: float, limit: str) -> InfeasibleSpecError:
    return InfeasibleSpecError(f"{field}={value:g} is infeasible: {limit}")


def _positive(default: float, description: str) -> Any:
    return Field(
        default=default, description=description, json_schema_extra={"exclusiveMinimum": 0}
    )


def _non_negative(default: float, description: str) -> Any:
    return Field(default=default, description=description, json_schema_extra={"minimum": 0})


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    section: ClassVar[str]
    # Fields whose range is not simply "> 0".
    non_negative: ClassVar[frozenset[str]] = frozenset()
    angles: ClassVar[dict[str, tuple[float, float]]] = {}

    @field_validator("*")
    @classmethod
    def _range(cls, value: Any, info: ValidationInfo) -> Any:
        """Range checks written by hand so the message carries field, value and limit."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return value
        name = str(info.field_name)
        field = f"{cls.section}.{name}"
        if not math.isfinite(value):
            raise InfeasibleSpecError(f"{field}={value} is infeasible: must be a finite number")
        if name in cls.angles:
            low, high = cls.angles[name]
            if name in cls.non_negative:
                if not 0 <= value < high:
                    raise _infeasible(field, value, f"must be >= 0 and < {high:g}")
            elif not low < value < high:
                raise _infeasible(field, value, f"must be > {low:g} and < {high:g}")
        elif name in cls.non_negative:
            if value < 0:
                raise _infeasible(field, value, "must be >= 0")
        elif value <= 0:
            raise _infeasible(field, value, "must be > 0")
        return value


class HandleSpec(_Section):
    section = "handle"
    non_negative = frozenset({"draft_angle_deg"})
    angles = {"draft_angle_deg": (0.0, 90.0)}

    length_mm: float = _positive(150, "Length of the conical handle, end cap included")
    grip_diameter_mm: float = _positive(26, "Outer diameter at mid-length")
    draft_angle_deg: float = _non_negative(
        1.5, "Half-angle of the outer cone (widest at the bottom)"
    )
    wall_thickness_mm: float = _positive(
        1.6, "Shell wall, measured perpendicular to the outer surface"
    )
    end_cap_length_mm: float = _positive(12, "Length of the plug closing the bottom opening")

    @property
    def draft_rad(self) -> float:
        return math.radians(self.draft_angle_deg)

    def outer_radius(self, z: float) -> float:
        return self.grip_diameter_mm / 2 - (z - self.length_mm / 2) * math.tan(self.draft_rad)

    def inner_radius(self, z: float) -> float:
        """Radius of the hollow: the outer cone offset inwards by the wall thickness."""
        return self.outer_radius(z) - self.wall_thickness_mm / math.cos(self.draft_rad)

    @property
    def seat_radius(self) -> float:
        """Cylindrical seat of the end cap: the hollow's radius where the seat ends."""
        return self.inner_radius(self.end_cap_length_mm)

    @property
    def plug_radius(self) -> float:
        return self.seat_radius - END_CAP_DIAMETRAL_CLEARANCE_MM / 2


class NeckSpec(_Section):
    section = "neck"
    angles = {"head_angle_deg": (-90.0, 90.0)}

    length_mm: float = _positive(30, "Length of the taper between handle and boss")
    diameter_mm: float = _positive(12, "Diameter at the end of the neck taper")
    head_angle_deg: float = Field(
        default=10,
        description="Angle between head axis and handle axis (rotation about X)",
        json_schema_extra={"exclusiveMinimum": -90, "exclusiveMaximum": 90},
    )
    boss_length_mm: float = _positive(14, "Length of the boss that carries the socket")
    boss_diameter_mm: float = _positive(12, "Outer diameter of the boss")


class HeadCouplingSpec(_Section):
    section = "head_coupling"
    non_negative = frozenset({"socket_clearance_mm"})

    stem_diameter_mm: float = _positive(5.0, "Diameter of the brush-head stem")
    socket_clearance_mm: float = _non_negative(
        0.2, "Diametral clearance: socket diameter minus stem diameter"
    )
    socket_depth_mm: float = _positive(12, "Depth of the socket in the boss")

    @property
    def socket_radius(self) -> float:
        return (self.stem_diameter_mm + self.socket_clearance_mm) / 2


class BrushHeadSpec(_Section):
    section = "brush_head"

    length_mm: float = _positive(28, "Plate length along the head axis")
    width_mm: float = _positive(12, "Plate width")
    thickness_mm: float = _positive(8, "Plate thickness")
    stem_length_mm: float = _positive(12, "Stem length")


class CavitySpec(_Section):
    section = "cavity"
    non_negative = frozenset({"radial_clearance_mm", "axial_clearance_mm"})

    envelope_diameter_mm: float = _positive(16, "Diameter of the battery + motor stack")
    envelope_length_mm: float = _positive(90, "Length of the battery + motor stack")
    radial_clearance_mm: float = _non_negative(0.5, "Clearance around the stack (per side)")
    axial_clearance_mm: float = _non_negative(3.0, "Total clearance along the stack")

    @property
    def radius(self) -> float:
        return self.envelope_diameter_mm / 2 + self.radial_clearance_mm

    @property
    def length_mm(self) -> float:
        return self.envelope_length_mm + self.axial_clearance_mm


class SealSpec(_Section):
    section = "seal"

    ipx7_required: bool = Field(default=True, description="If false, no grooves are built")
    groove_at_end_cap: bool = Field(default=True, description="O-ring groove on the end cap")
    groove_at_coupling: bool = Field(default=True, description="Shaft-seal groove in the socket")
    o_ring_cross_section_mm: float = _positive(
        1.5, "O-ring cross-section (recorded; the ring itself is not modelled)"
    )
    groove_width_mm: float = _positive(2.0, "Groove width along the axis")
    groove_depth_mm: float = _positive(1.2, "Groove depth")

    @property
    def builds_end_cap_groove(self) -> bool:
        return self.ipx7_required and self.groove_at_end_cap

    @property
    def builds_coupling_groove(self) -> bool:
        return self.ipx7_required and self.groove_at_coupling


class DesignSpec(BaseModel):
    """A complete toothbrush. `DesignSpec()` is valid and buildable."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    handle: HandleSpec = Field(default_factory=HandleSpec)
    neck: NeckSpec = Field(default_factory=NeckSpec)
    head_coupling: HeadCouplingSpec = Field(default_factory=HeadCouplingSpec)
    brush_head: BrushHeadSpec = Field(default_factory=BrushHeadSpec)
    cavity: CavitySpec = Field(default_factory=CavitySpec)
    seal: SealSpec = Field(default_factory=SealSpec)

    @property
    def cavity_bottom_z(self) -> float:
        return self.handle.end_cap_length_mm

    @property
    def cavity_top_z(self) -> float:
        return self.handle.end_cap_length_mm + self.cavity.length_mm

    @model_validator(mode="after")
    def _feasible(self) -> "DesignSpec":
        check_feasibility(self)
        return self

    def sha256(self) -> str:
        canonical = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def check_feasibility(spec: DesignSpec) -> None:
    """Cross-field checks. Raises InfeasibleSpecError naming the field, value and limit."""
    h, n, c, cav, s = spec.handle, spec.neck, spec.head_coupling, spec.cavity, spec.seal

    top_radius = h.outer_radius(h.length_mm)
    if top_radius <= 0:
        limit = math.degrees(math.atan(h.grip_diameter_mm / h.length_mm))
        raise _infeasible(
            "handle.draft_angle_deg",
            h.draft_angle_deg,
            f"the outer radius at the top would be {_num(top_radius)}; with grip diameter "
            f"{h.grip_diameter_mm:g} and length {h.length_mm:g} the draft must be < {_num(limit)}",
        )
    if h.end_cap_length_mm >= h.length_mm:
        raise _infeasible(
            "handle.end_cap_length_mm",
            h.end_cap_length_mm,
            f"must be < handle.length_mm {h.length_mm:g}",
        )
    if spec.cavity_top_z >= h.length_mm:
        raise _infeasible(
            "cavity.envelope_length_mm",
            cav.envelope_length_mm,
            f"end cap {h.end_cap_length_mm:g} + envelope + axial clearance "
            f"{cav.axial_clearance_mm:g} must be < handle.length_mm {h.length_mm:g}",
        )

    narrowest = h.outer_radius(spec.cavity_top_z)
    where = f"at the narrowest point (z={_num(spec.cavity_top_z)})"
    if cav.radius >= narrowest:
        raise _infeasible(
            "handle.grip_diameter_mm",
            h.grip_diameter_mm,
            f"cavity radius {_num(cav.radius)} must be < outer radius {_num(narrowest)} {where}",
        )
    # The wall is measured perpendicular to the cone, hence the cosine. The epsilon keeps a
    # wall of exactly the limit feasible despite floating point.
    max_wall = (narrowest - cav.radius) * math.cos(h.draft_rad)
    if h.wall_thickness_mm > max_wall + 1e-9:
        raise _infeasible(
            "handle.wall_thickness_mm",
            h.wall_thickness_mm,
            f"cavity radius {_num(cav.radius)} + wall must be <= outer radius "
            f"{_num(narrowest)} {where}, so the wall can be at most {_num(max_wall)}",
        )

    if c.socket_depth_mm >= n.boss_length_mm:
        raise _infeasible(
            "head_coupling.socket_depth_mm",
            c.socket_depth_mm,
            f"must be < neck.boss_length_mm {n.boss_length_mm:g}",
        )
    boss_radius = n.boss_diameter_mm / 2
    if c.socket_radius >= boss_radius:
        raise _infeasible(
            "head_coupling.stem_diameter_mm",
            c.stem_diameter_mm,
            f"stem + clearance {c.socket_clearance_mm:g} must be < neck.boss_diameter_mm "
            f"{n.boss_diameter_mm:g}",
        )

    if s.builds_end_cap_groove:
        _check_groove(s, h.plug_radius, "end-cap plug radius", h.end_cap_length_mm, "end cap length")
    if s.builds_coupling_groove:
        _check_groove(
            s,
            boss_radius - c.socket_radius,
            "wall around the coupling socket",
            c.socket_depth_mm,
            "socket depth",
        )


def _check_groove(
    seal: SealSpec, wall: float, wall_name: str, length: float, length_name: str
) -> None:
    if seal.groove_depth_mm >= wall:
        raise _infeasible(
            "seal.groove_depth_mm", seal.groove_depth_mm, f"must be < {wall_name} {_num(wall)}"
        )
    if seal.groove_width_mm >= length:
        raise _infeasible(
            "seal.groove_width_mm", seal.groove_width_mm, f"must be < {length_name} {_num(length)}"
        )


def readable_validation_error(exc: ValidationError) -> str:
    """Pydantic's report without its boilerplate: one plain sentence per problem."""
    messages: list[str] = []
    for err in exc.errors(include_url=False):
        cause = (err.get("ctx") or {}).get("error")
        if isinstance(cause, InfeasibleSpecError):
            messages.append(str(cause))  # already names field, value and limit
        else:
            loc = ".".join(str(p) for p in err["loc"]) or "input"
            messages.append(f"{loc}={err.get('input')!r}: {err['msg']}")
    return "; ".join(messages)
