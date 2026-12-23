from __future__ import annotations

from dataclasses import dataclass

import cadquery as cq

from cad_mcp.geometry.brush_head import build_brush_head
from cad_mcp.geometry.common import OVERLAP_TOL_MM3
from cad_mcp.geometry.end_cap import build_end_cap
from cad_mcp.geometry.handle import HandleGeometry, build_handle
from cad_mcp.spec import DesignSpec, InfeasibleSpecError

PART_NAMES = ("handle_body", "end_cap", "brush_head")


@dataclass(frozen=True)
class ToothbrushModel:
    """All parts in one coordinate system: handle axis = Z, bottom at z = 0."""

    spec: DesignSpec
    handle: HandleGeometry
    end_cap: cq.Solid
    brush_head: cq.Solid

    @property
    def parts(self) -> dict[str, cq.Solid]:
        return dict(zip(PART_NAMES, (self.handle.body, self.end_cap, self.brush_head)))

    @property
    def compound(self) -> cq.Compound:
        return cq.Compound.makeCompound(list(self.parts.values()))

    @property
    def total_volume(self) -> float:
        return sum(p.Volume() for p in self.parts.values())


def build_model(spec: DesignSpec) -> ToothbrushModel:
    model = ToothbrushModel(
        spec=spec,
        handle=build_handle(spec),
        end_cap=build_end_cap(spec),
        brush_head=build_brush_head(spec),
    )
    # Only a steep head angle can do this: the head axis then leans back into the neck.
    overlap = model.handle.body.intersect(model.brush_head).Volume()
    if overlap > OVERLAP_TOL_MM3:
        raise InfeasibleSpecError(
            f"neck.head_angle_deg={spec.neck.head_angle_deg:g} is infeasible: the brush head "
            f"would overlap the handle body by {overlap:.4g} mm3 (limit 0); use a smaller angle, "
            "a longer boss or a narrower neck"
        )
    return model
