"""STEP and IGES writers plus the round-trip check both files must pass."""
from __future__ import annotations

import math
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import cadquery as cq
from OCP.IFSelect import IFSelect_ReturnStatus
from OCP.IGESControl import IGESControl_Controller, IGESControl_Reader, IGESControl_Writer
from pydantic import BaseModel

from cad_mcp.geometry.assembly import ToothbrushModel

Kind = Literal["step", "iges"]

CONTENT_TYPES: dict[Kind, str] = {"step": "model/step", "iges": "model/iges"}
MAX_VOLUME_ERROR_PERCENT = 0.1

# 1 = keep solids (manifold B-rep entities). OpenCascade's default, 0, writes loose surfaces
# and no solid survives a re-import.
IGES_BREP_MODE = 1


class RoundTripError(RuntimeError):
    """A written file does not read back as the model it came from."""


class RoundTrip(BaseModel):
    ok: bool
    solids: int
    volume_error_percent: float


@dataclass(frozen=True)
class ExportedFile:
    kind: Kind
    filename: str
    content: bytes
    roundtrip: RoundTrip


def write_step(model: ToothbrushModel, path: Path) -> None:
    assembly = cq.Assembly(name="toothbrush")
    for name, solid in model.parts.items():
        assembly.add(solid, name=name)
    assembly.export(str(path), exportType="STEP")


def write_iges(model: ToothbrushModel, path: Path) -> None:
    IGESControl_Controller.Init_s()
    writer = IGESControl_Writer("MM", IGES_BREP_MODE)
    if not writer.AddShape(model.compound.wrapped):
        raise RoundTripError("iges export failed: OpenCascade rejected the shape")
    writer.ComputeModel()
    if not writer.Write(str(path)):
        raise RoundTripError("iges export failed: the file could not be written")


def read_step(path: Path) -> list[cq.Solid]:
    return cq.importers.importStep(str(path)).solids().vals()


def read_iges(path: Path) -> list[cq.Solid]:
    reader = IGESControl_Reader()
    if reader.ReadFile(str(path)) != IFSelect_ReturnStatus.IFSelect_RetDone:
        return []
    reader.TransferRoots()
    return cq.Shape.cast(reader.OneShape()).Solids()


def check_roundtrip(solids: list[cq.Solid], model: ToothbrushModel) -> RoundTrip:
    expected = model.total_volume
    error = abs(sum(s.Volume() for s in solids) - expected) / expected * 100
    ok = (
        len(solids) == len(model.parts)
        and math.isfinite(error)
        and error <= MAX_VOLUME_ERROR_PERCENT
    )
    return RoundTrip(ok=ok, solids=len(solids), volume_error_percent=round(error, 6))


def export_files(model: ToothbrushModel, design_name: str) -> list[ExportedFile]:
    """Write both formats, re-import each and compare. Raises RoundTripError on a mismatch."""
    exported: list[ExportedFile] = []
    with tempfile.TemporaryDirectory(prefix="cad-mcp-") as tmp:
        for kind, write, read in (
            ("step", write_step, read_step),
            ("iges", write_iges, read_iges),
        ):
            path = Path(tmp) / f"{design_name}.{kind}"
            write(model, path)
            result = check_roundtrip(read(path), model)
            if not result.ok:
                raise RoundTripError(
                    f"{kind} round trip failed: re-import gave {result.solids} solid(s) "
                    f"(expected {len(model.parts)}) with a volume error of "
                    f"{result.volume_error_percent:g}% (limit {MAX_VOLUME_ERROR_PERCENT:g}%); "
                    "nothing was uploaded"
                )
            exported.append(ExportedFile(kind, path.name, path.read_bytes(), result))
    return exported
