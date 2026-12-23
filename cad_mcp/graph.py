"""Feature list and mates: what the parts consist of and how they connect."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

from cad_mcp.geometry.assembly import ToothbrushModel
from cad_mcp.metrics import GROOVE_FEATURES, Metrics, spigot_clearance, without_method

FeatureType = Literal[
    "handle", "neck", "boss", "socket", "cavity", "end_cap", "brush_head", "seal_groove"
]

# Features that are cut into or grown on the handle_body part.
HANDLE_BODY_FEATURES = ("handle", "neck", "boss", "socket", "cavity", GROOVE_FEATURES["coupling_shaft"])


class Feature(BaseModel):
    name: str
    type: FeatureType
    parameters: dict[str, Any]
    metrics: dict[str, Any]


class Mate(BaseModel):
    a: str
    b: str
    kind: Literal["insert", "screw_in", "seal"]
    # Diametral clearance of the joint (for a seal: of the joint it seals).
    clearance_mm: float


def build_features(model: ToothbrushModel, metrics: Metrics) -> list[Feature]:
    s = model.spec
    neck = s.neck.model_dump()
    coupling = without_method(metrics.coupling)

    def part(name: str) -> dict[str, Any]:
        return without_method(metrics.parts[name])

    features = [
        Feature(
            name="handle",
            type="handle",
            parameters=s.handle.model_dump(),
            metrics=without_method(metrics.handle),
        ),
        Feature(
            name="neck",
            type="neck",
            parameters={k: neck[k] for k in ("length_mm", "diameter_mm")},
            metrics={},
        ),
        Feature(
            name="boss",
            type="boss",
            parameters={k: neck[k] for k in ("boss_length_mm", "boss_diameter_mm", "head_angle_deg")},
            metrics=without_method(metrics.head),
        ),
        Feature(
            name="socket",
            type="socket",
            parameters=s.head_coupling.model_dump(),
            metrics=coupling,
        ),
        Feature(
            name="cavity",
            type="cavity",
            parameters=s.cavity.model_dump(),
            metrics=without_method(metrics.cavity),
        ),
        Feature(
            name="end_cap",
            type="end_cap",
            parameters={"length_mm": s.handle.end_cap_length_mm},
            metrics=part("end_cap"),
        ),
        Feature(
            name="brush_head",
            type="brush_head",
            parameters={
                **s.brush_head.model_dump(),
                "stem_diameter_mm": s.head_coupling.stem_diameter_mm,
            },
            metrics=part("brush_head"),
        ),
    ]
    for b in metrics.seal.water_ingress_boundaries:
        if b.groove_present:
            features.append(
                Feature(
                    name=GROOVE_FEATURES[b.name],
                    type="seal_groove",
                    parameters={
                        "groove_width_mm": s.seal.groove_width_mm,
                        "groove_depth_mm": s.seal.groove_depth_mm,
                        "o_ring_cross_section_mm": s.seal.o_ring_cross_section_mm,
                    },
                    metrics={
                        "groove_width_mm": b.groove_width_mm,
                        "groove_depth_mm": b.groove_depth_mm,
                    },
                )
            )
    return features


def build_mates(model: ToothbrushModel, metrics: Metrics) -> list[Mate]:
    shaft = metrics.coupling.diametral_clearance_mm
    spigot = spigot_clearance(model)
    mates = [
        Mate(a="brush_head.stem", b="handle_body.socket", kind="insert", clearance_mm=shaft),
        Mate(a="end_cap.spigot", b="handle_body.cavity_opening", kind="insert", clearance_mm=spigot),
    ]
    present = {b.name for b in metrics.seal.water_ingress_boundaries if b.groove_present}
    if "end_cap_joint" in present:
        mates.append(
            Mate(
                a="end_cap.o_ring_groove",
                b="handle_body.cavity_opening",
                kind="seal",
                clearance_mm=spigot,
            )
        )
    if "coupling_shaft" in present:
        mates.append(
            Mate(
                a="handle_body.shaft_seal_groove",
                b="brush_head.stem",
                kind="seal",
                clearance_mm=shaft,
            )
        )
    return mates
