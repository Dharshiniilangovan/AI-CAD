"""Command-line client for a running cad-mcp server.

python -m cad_mcp.demo list-tools
python -m cad_mcp.demo export-default [--design-name N] [--design-id UUID] [--parent-version N]
    [--no-ipx7] [--wall MM] [--head-angle DEG]
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from typing import Any

from mcp import Client

DEFAULT_URL = "http://localhost:8001/mcp"


class DemoToolError(RuntimeError):
    pass


async def list_tools(url: str) -> list[str]:
    async with Client(url) as client:
        return [tool.name for tool in (await client.list_tools()).tools]


async def call_tool(url: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    async with Client(url) as client:
        result = await client.call_tool(name, arguments)
    if result.is_error:
        raise DemoToolError(
            "\n".join(getattr(c, "text", "") for c in result.content) or "tool failed"
        )
    return dict(result.structured_content or {})


def spec_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """Only what was asked for; the server fills in every other default."""
    spec: dict[str, Any] = {}
    if args.wall is not None:
        spec["handle"] = {"wall_thickness_mm": args.wall}
    if args.head_angle is not None:
        spec["neck"] = {"head_angle_deg": args.head_angle}
    if args.no_ipx7:
        spec["seal"] = {"ipx7_required": False}
    return spec


def print_summary(result: dict[str, Any]) -> None:
    metrics = result["metrics"]
    handle, cavity, coupling = metrics["handle"], metrics["cavity"], metrics["coupling"]

    print(f"design_id: {result['design_id']}")
    print(f"version: {result['version']} (created={result['created']})")
    print(f"spec_sha256: {result['spec_sha256']}")
    print(f"\nartifacts ({len(result['artifacts'])}):")
    for a in result["artifacts"]:
        print(f"  {a['kind']:<5} id={a['artifact_id']} size_bytes={a['size_bytes']}")
        print(f"        key={a['object_key']}")
        print(f"        sha256={a['sha256']}")
    print("\nroundtrip:")
    for kind, rt in result["roundtrip"].items():
        print(
            f"  {kind:<5} ok={rt['ok']} solids={rt['solids']} "
            f"volume_error_percent={rt['volume_error_percent']}"
        )
    print(f"\nparts ({len(metrics['parts'])}):")
    for name, p in metrics["parts"].items():
        print(
            f"  {name:<12} valid={p['is_valid']} solids={p['solid_count']} "
            f"volume_mm3={p['volume_mm3']} bbox_mm={p['bbox_mm']}"
        )
    print(f"  total_volume_mm3={metrics['assembly']['total_volume_mm3']}")
    print(f"  overall_bbox_mm={metrics['assembly']['overall_bbox_mm']}")

    print("\nmetrics:")
    for section, keys in (
        (
            handle,
            (
                "length_mm",
                "grip_diameter_mm",
                "measured_draft_angle_deg",
                "min_wall_thickness_mm",
                "min_wall_at_z_mm",
            ),
        ),
        (
            cavity,
            (
                "cavity_volume_mm3",
                "hollow_volume_mm3",
                "envelope_volume_mm3",
                "margin_percent",
                "fits_inside_body",
            ),
        ),
        (coupling, ("stem_diameter_mm", "socket_diameter_mm", "diametral_clearance_mm")),
        (metrics["head"], ("head_angle_deg",)),
    ):
        for key in keys:
            print(f"  {key}={section[key]} ({section['method'][key]})")

    boundaries = metrics["seal"]["water_ingress_boundaries"]
    print(f"\nwater_ingress_boundaries ({len(boundaries)}):")
    for b in boundaries:
        print(
            f"  {b['name']}: groove_present={b['groove_present']} "
            f"width_mm={b['groove_width_mm']} depth_mm={b['groove_depth_mm']}"
        )
    print(f"undercuts ({len(metrics['undercuts'])}):")
    for u in metrics["undercuts"]:
        print(f"  {u['feature']}: justified={u['justified']} ({u['reason']})")
    print(f"mates ({len(result['mates'])}):")
    for m in result["mates"]:
        print(f"  {m['a']} <-> {m['b']} [{m['kind']}] clearance_mm={m['clearance_mm']}")


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS: otherwise the subcommand's default would overwrite a --url given before it.
    common.add_argument(
        "--url", default=argparse.SUPPRESS, help=f"MCP endpoint (default {DEFAULT_URL})"
    )
    parser = argparse.ArgumentParser(prog="python -m cad_mcp.demo", parents=[common])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list-tools", parents=[common], help="print the tool names")
    export = commands.add_parser(
        "export-default", parents=[common], help="build, export and upload the default design"
    )
    export.add_argument("--design-name", default="toothbrush")
    export.add_argument("--design-id", metavar="UUID", help="add a version to this design")
    export.add_argument("--parent-version", type=int, metavar="N", help="version it derives from")
    export.add_argument("--no-ipx7", action="store_true", help="build without seal grooves")
    export.add_argument("--wall", type=float, metavar="MM", help="handle wall thickness")
    export.add_argument("--head-angle", type=float, metavar="DEG", help="head angle")
    args = parser.parse_args(argv)
    args.url = getattr(args, "url", DEFAULT_URL)
    return args


def _root_cause(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.ERROR)
    args = parse_args(argv)
    try:
        if args.command == "list-tools":
            print("\n".join(asyncio.run(list_tools(args.url))))
        else:
            arguments: dict[str, Any] = {
                "spec": spec_from_args(args),
                "design_name": args.design_name,
            }
            if args.design_id is not None:
                arguments["design_id"] = args.design_id
            if args.parent_version is not None:
                arguments["parent_version"] = args.parent_version
            print_summary(asyncio.run(call_tool(args.url, "export_step_iges", arguments)))
    except Exception as exc:
        cause = _root_cause(exc)
        if isinstance(cause, DemoToolError):
            print(f"tool error: {cause}", file=sys.stderr)
            return 1
        print(f"could not talk to {args.url}: {type(cause).__name__}: {cause}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
