"""STEP and IGES writers plus the round-trip check both files must pass, and the mesh (binary STL)
the UI viewer shows, tessellated from a stored STEP file."""
from __future__ import annotations

import math
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import cadquery as cq
from OCP.Bnd import Bnd_Box
from OCP.BRepBndLib import BRepBndLib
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


# ------------------------------------------------------------------ mesh for the 3D viewer

# Fixed tessellation: 0.1 mm chord deviation, 0.2 rad angular deviation. On the default toothbrush
# that is about 5,100 triangles (250 KB) with a bounding box within 0.1 % of the solid's.
MESH_TOLERANCE_MM = 0.1
MESH_ANGULAR_TOLERANCE_RAD = 0.2
STL_HEADER_BYTES = 80
STL_TRIANGLE_BYTES = 50


class MeshError(ValueError):
    """The bytes are not a STEP file with at least one solid."""


@dataclass(frozen=True)
class Mesh:
    content: bytes  # binary STL, millimetres, the STEP file's own coordinates
    triangles: int
    solids: int
    bbox_mm: tuple[float, float, float]  # of the STEP solids (x, y, z lengths)


def mesh_from_step(
    step: bytes,
    tolerance: float = MESH_TOLERANCE_MM,
    angular_tolerance: float = MESH_ANGULAR_TOLERANCE_RAD,
) -> Mesh:
    """Tessellate the solids of a STEP file (read with read_step, as the round trip does) into a
    binary STL. The viewer thus shows exactly the solid the STEP file holds."""
    with tempfile.TemporaryDirectory(prefix="cad-mcp-mesh-") as tmp:
        step_path = Path(tmp) / "model.step"
        step_path.write_bytes(step)
        try:
            solids = read_step(step_path)
        except Exception as exc:  # the importer raises a bare ValueError or OCP errors
            raise MeshError(f"the file could not be read as STEP: {exc}") from exc
        if not solids:
            raise MeshError("the STEP file contains no solid")
        compound = cq.Compound.makeCompound(solids)
        stl_path = Path(tmp) / "model.stl"
        cq.exporters.export(
            compound,
            str(stl_path),
            exportType="STL",
            tolerance=tolerance,
            angularTolerance=angular_tolerance,
        )
        content = stl_path.read_bytes()
    triangles = stl_triangle_count(content)
    if triangles == 0:
        raise MeshError("tessellation produced no triangles")
    return Mesh(content, triangles, len(solids), exact_bbox(compound))


def exact_bbox(shape: cq.Shape) -> tuple[float, float, float]:
    """Lengths of the B-rep bounding box. Shape.BoundingBox() switches to the triangulation once a
    shape has been meshed (about 0.1 mm larger here); this never uses it."""
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape.wrapped, box, False, False)
    x0, y0, z0, x1, y1, z1 = box.Get()
    return x1 - x0, y1 - y0, z1 - z0


def stl_triangle_count(content: bytes) -> int:
    """Triangles in a binary STL, after checking the length matches the header's count."""
    if len(content) < STL_HEADER_BYTES + 4:
        raise MeshError("the STL is shorter than its header")
    (count,) = struct.unpack_from("<I", content, STL_HEADER_BYTES)
    if len(content) != STL_HEADER_BYTES + 4 + STL_TRIANGLE_BYTES * count:
        raise MeshError("the STL is not binary or its length does not match its triangle count")
    return count
