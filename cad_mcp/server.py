"""The MCP server: five tools over streamable HTTP at /mcp, plus a plain GET /health and the
POST /mesh route the backend uses for the UI's 3D viewer (not an MCP tool: agents never need it)."""
from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Annotated, Any, TypeVar

import cadquery as cq
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field, ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from cad_mcp import service
from cad_mcp.backend_client import BackendClient
from cad_mcp.export import MESH_ANGULAR_TOLERANCE_RAD, MESH_TOLERANCE_MM, MeshError, RoundTripError
from cad_mcp.spec import (
    BrushHeadSpec,
    CavitySpec,
    DesignSpec,
    HandleSpec,
    HeadCouplingSpec,
    InfeasibleSpecError,
    NeckSpec,
    SealSpec,
    readable_validation_error,
)
from cad_mcp.storage import ArtifactStore, StorageError

MCP_PATH = "/mcp"
MESH_PATH = "/mesh"
MAX_STEP_BYTES = 50 * 1024 * 1024
STL_CONTENT_TYPE = "model/stl"
DEFAULT_PORT = 8001
# Host headers the server answers to (DNS-rebinding protection).
ALLOWED_HOSTS = ("cad-mcp", "localhost", "127.0.0.1")

INSTRUCTIONS = (
    "Builds a parametric electric toothbrush in CadQuery and measures the result. Units are "
    "millimetres and degrees. Only geometrically impossible input is rejected; design rules are "
    "not checked here. export_step_iges is the only tool that stores files; it also registers "
    "them in the backend as a numbered design version."
)

T = TypeVar("T")


class CadMCPServer(MCPServer):
    """MCPServer whose argument errors read as plain sentences instead of pydantic dumps."""

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> Any:
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, ValidationError) and type(exc) is ToolError:
                message = f"Error executing tool {name}: {readable_validation_error(cause)}"
                raise ToolError(message) from cause
            raise


def _run(work: Callable[[], T]) -> T:
    """The SDK hides the text of any exception but ToolError, so expected ones are converted."""
    try:
        return work()
    except (
        InfeasibleSpecError,
        service.ModellingError,
        service.BackendIngestError,
        RoundTripError,
        StorageError,
    ) as exc:
        raise ToolError(str(exc)) from exc


def create_server(store: ArtifactStore, backend: BackendClient) -> CadMCPServer:
    server = CadMCPServer("cad_mcp", instructions=INSTRUCTIONS)

    # Plain (non-async) functions: the SDK runs them in worker threads, so a build does not
    # block /health or other requests.

    @server.tool()
    def build_handle(
        handle: HandleSpec, neck: NeckSpec, cavity: CavitySpec
    ) -> service.HandleResult:
        """Build and measure handle_body: shell, cavity, neck and boss. Uploads nothing."""
        return _run(lambda: service.build_handle(handle, neck, cavity))

    @server.tool()
    def build_head_coupling(
        head_coupling: HeadCouplingSpec, brush_head: BrushHeadSpec, neck: NeckSpec
    ) -> service.HeadCouplingResult:
        """Build the socket and brush head; measure clearance, head angle and the mate."""
        return _run(lambda: service.build_head_coupling(head_coupling, brush_head, neck))

    @server.tool()
    def build_cavity(cavity: CavitySpec, handle: HandleSpec) -> service.CavityResult:
        """Build the battery/motor cavity; measure its margin and whether it fits the handle."""
        return _run(lambda: service.build_cavity(cavity, handle))

    @server.tool()
    def build_seal_groove(
        seal: SealSpec, handle: HandleSpec, head_coupling: HeadCouplingSpec
    ) -> service.SealGrooveResult:
        """Build the O-ring grooves; report water-ingress boundaries and undercuts."""
        return _run(lambda: service.build_seal_groove(seal, handle, head_coupling))

    @server.tool()
    def export_step_iges(
        spec: DesignSpec,
        design_name: Annotated[
            str,
            Field(
                description="Base name of the files",
                json_schema_extra={"pattern": service.DESIGN_NAME_PATTERN},
            ),
        ] = "toothbrush",
        design_id: Annotated[
            str | None,
            Field(description="Add a new version to this design (UUID); omit to create a design"),
        ] = None,
        parent_version: Annotated[
            int | None, Field(description="Version of that design this one derives from")
        ] = None,
        run_id: Annotated[
            str | None, Field(description="Run (UUID) this export belongs to, for the audit trail")
        ] = None,
    ) -> service.ExportResult:
        """Build the whole toothbrush, validate STEP and IGES by re-import, store both and
        register them as the next version of a design in the backend."""
        return _run(
            lambda: service.export_step_iges(
                spec,
                design_name,
                store,
                backend,
                design_id=design_id,
                parent_version=parent_version,
                run_id=run_id,
            )
        )

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "cadquery": cq.__version__})

    @server.custom_route(MESH_PATH, methods=["POST"])
    async def mesh(request: Request) -> Response:
        """Body: a STEP file. Reply: its solids as a binary STL (millimetres, fixed tolerance)."""
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_STEP_BYTES:
            return _mesh_error(413, f"the STEP file is larger than {MAX_STEP_BYTES} bytes")
        body = await request.body()
        if len(body) > MAX_STEP_BYTES:
            return _mesh_error(413, f"the STEP file is larger than {MAX_STEP_BYTES} bytes")
        if not body:
            return _mesh_error(422, "the request body is empty: send the STEP file")
        try:
            result = await run_in_threadpool(service.mesh_step, body)
        except MeshError as exc:
            return _mesh_error(422, str(exc))
        x, y, z = result.bbox_mm
        return Response(
            result.content,
            media_type=STL_CONTENT_TYPE,
            headers={
                "X-Mesh-Triangles": str(result.triangles),
                "X-Mesh-Solids": str(result.solids),
                "X-Mesh-Bbox-Mm": f"{x:.6f},{y:.6f},{z:.6f}",
                "X-Mesh-Tolerance": f"{MESH_TOLERANCE_MM:g}mm,{MESH_ANGULAR_TOLERANCE_RAD:g}rad",
            },
        )

    return server


def _mesh_error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=status)


def create_app(store: ArtifactStore, backend: BackendClient) -> Starlette:
    hosts = [entry for h in ALLOWED_HOSTS for entry in (h, f"{h}:*")]
    return create_server(store, backend).streamable_http_app(
        streamable_http_path=MCP_PATH,
        # Every call is self-contained, so there is no session to lose on a restart.
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=hosts, allowed_origins=[f"http://{h}" for h in hosts]
        ),
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    store = ArtifactStore.from_env()
    store.ensure_bucket_in_background()
    port = int(os.environ.get("MCP_PORT", DEFAULT_PORT))
    uvicorn.run(create_app(store, BackendClient.from_env()), host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    main()
