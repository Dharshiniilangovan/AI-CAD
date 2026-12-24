# cad-mcp

Parametric electric toothbrush in [CadQuery](https://cadquery.readthedocs.io) (OpenCascade),
exposed as MCP tools over streamable HTTP. A design spec goes in; measured metrics, a feature/mate
graph and validated STEP + IGES files come out. Units are millimetres and degrees.

The service builds whatever is geometrically possible and **measures** it. It rejects only input
that cannot exist (for example a wall that leaves no room for the cavity). Design rules such as
minimum wall or draft are not checked here.

| Endpoint | |
| --- | --- |
| `http://cad-mcp:8001/mcp` (host: `localhost:8001/mcp`) | MCP, streamable HTTP |
| `GET /health` | `{"status": "ok", "cadquery": "<version>"}` |
| `POST /mesh` | Body: a STEP file. Reply: its solids as a binary STL (`model/stl`, mm), with `X-Mesh-Triangles`, `X-Mesh-Solids`, `X-Mesh-Bbox-Mm` (exact B-rep box) and `X-Mesh-Tolerance` (`0.1mm,0.2rad`). 422 if the file holds no solid, 413 above 50 MB. Stores nothing. Used by the backend for the UI's 3D viewer; not an MCP tool. |

Only the `Host` names `cad-mcp`, `localhost` and `127.0.0.1` are accepted on `/mcp`.

## Try it

```sh
docker compose up -d --build cad-mcp
docker compose exec cad-mcp python -m cad_mcp.demo list-tools
docker compose exec cad-mcp python -m cad_mcp.demo export-default \
    [--design-name N] [--no-ipx7] [--wall MM] [--head-angle DEG]
docker compose exec cad-mcp pytest -q
```

The demo exits 1 on a tool error and 2 if the server cannot be reached. The code is copied into the
image, so rebuild after a change.

## Tools

| Tool | Input | Returns |
| --- | --- | --- |
| `build_handle` | `handle`, `neck`, `cavity` | `handle_body` metrics and features |
| `build_head_coupling` | `head_coupling`, `brush_head`, `neck` | coupling and head metrics, the mate |
| `build_cavity` | `cavity`, `handle` | cavity metrics, `fits_inside_body` |
| `build_seal_groove` | `seal`, `handle`, `head_coupling` | `water_ingress_boundaries`, `undercuts` |
| `export_step_iges` | `spec`, `design_name="toothbrush"`, optional `design_id`, `parent_version`, `run_id` | `design_id`, `version`, `created`, artifacts, all metrics, features, mates, round trip |

Every section accepts `{}` for its defaults (see `spec.py`). Only `export_step_iges` stores files.

**`assumed_defaults`.** The first four tools each receive only part of the spec, but every build
needs all of it: `build_seal_groove`, for example, gets no `neck`, which holds the boss diameter.
Missing sections are filled with their defaults, and the result lists those sections and values
under `assumed_defaults`. If the given input is infeasible only against such a default, the error
names the assumed sections. Use `export_step_iges` to set everything.

## Parts

One coordinate system: handle axis = Z, bottom at z = 0.

- **`handle_body`**: a cone of `handle.length_mm`, widest at the bottom, then the neck taper and a
  boss tilted about X by `head_angle_deg`. Inside is a hollow that follows the outer cone, offset
  by `wall_thickness_mm` and open at the bottom, plus the coupling socket.
- **`end_cap`**: a solid plug in a cylindrical seat, flush with z = 0.
- **`brush_head`**: a rounded plate with a stem, seated in the socket.

`handle.length_mm` covers the cone, end cap included. Neck and boss come on top, so the bounding
box of `handle_body` is taller (194.8 mm for the default spec).

A head angle so steep that the brush head would cut into the handle is rejected, since two solids
cannot share the same space.

The **cavity** (envelope + clearances, Ø17 × 93 mm by default) is the space reserved for battery and
motor, and must fit inside the hollow. `cavity_volume_mm3` is that reserved space and is what
`margin_percent` uses; `hollow_volume_mm3` is the larger void that really exists above the end cap.

## Metrics

Each section has a `method` map. `measured` values are read off the finished solids:

| Metric | How |
| --- | --- |
| volumes, bounding boxes, solid count, validity | OpenCascade, per part |
| `length_mm` | height of the handle's outer cone face |
| `grip_diameter_mm` | horizontal section at mid-length |
| `measured_draft_angle_deg` | sections at 25 % and 75 % of the length |
| `min_wall_thickness_mm`, `min_wall_at_z_mm` | shortest distance between outside and hollow faces (an offset shell has its minimum along the whole length; the lowest point is reported) |
| `fits_inside_body` | overlap of cavity and body is empty |
| stem/socket diameter, clearance, head angle | radius and axis of the cylindrical faces |
| groove width and depth | groove face against the face it is cut into |

`envelope_volume_mm3` is `analytic` (battery and motor are not modelled), and so is
`margin_percent`, which depends on it. Values are rounded to 4 decimals, so identical specs give
identical metrics.

## Export and storage

Both files are written, re-imported and compared (3 solids, total volume within 0.1 %) before
anything is uploaded. Each file gets its own UUID:

```
cad-artifacts/artifacts/{artifact_id}/{design_name}.step | .iges
cad-artifacts/artifacts/{artifact_id}/meta.json
```

If an upload fails partway, the objects from that call are removed and the tool returns an error.
The bucket is created in the background with retries, so the service starts without MinIO.

## Registering exports in the backend

After the upload, `export_step_iges` posts the result to the backend (`BACKEND_URL`, default
`http://backend:8000`) at `POST /api/v1/designs/ingest`, with headers `X-Actor: cad-mcp` and
`X-Actor-Type: system`. The backend records it as the next numbered version of a design (a new
design unless `design_id` is given), registers both files as artifacts and writes the audit events.

- The backend call is retried only on connection errors, timeouts and 5xx: 3 attempts, 0.5 s then
  1.5 s apart, 15 s timeout each. A 4xx is never retried.
- **Rejected (4xx):** the objects this call just uploaded are deleted and the tool error carries the
  backend's message.
- **No answer (after the retries):** nothing is deleted, because the ingest may have succeeded. It is
  idempotent, so repeating it is safe. The tool error says the ingest failed and lists the kept
  artifact ids.
- If the geometry, the round trip or the upload fails, the backend is never called.

The service still starts when the backend is down; only `export_step_iges` needs it.

## Known simplifications

- **No drive-shaft passage.** The body is solid between the top of the cavity and the socket; the
  spec defines no shaft hole, so motor and brush head are not mechanically connected.
- The end cap is a plain plug with a fixed diametral clearance of 0.2 mm
  (`END_CAP_DIAMETRAL_CLEARANCE_MM`): no thread, snap or flange.
- `length_mm` is the exposed height of the outer cone, so it reads short if a very large, steeply
  tilted boss swallows the top of the handle.
- O-rings, battery, motor and bristles are not modelled. `o_ring_cross_section_mm` is only recorded.
- Groove depth is limited by the end-cap plug radius and by the boss wall around the socket, not by
  the handle wall.
