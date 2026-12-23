"""A minimal client for the cad-mcp tools: JSON-RPC `tools/list` and `tools/call` over MCP's
streamable HTTP transport. cad-mcp runs stateless (every call is self-contained), so no session or
`initialize` handshake is needed. The reply is either JSON or one server-sent `message` event."""
from __future__ import annotations

import itertools
import json
from typing import Any, Protocol

import httpx

PROTOCOL_VERSION = "2025-06-18"


class CadToolError(Exception):
    """The tool ran and refused: the input is invalid or the geometry cannot exist. Not retried."""


class CadToolUnavailable(Exception):
    """cad-mcp could not be reached or gave no usable answer."""


class CadTools(Protocol):
    def list_tools(self) -> list[dict[str, Any]]: ...

    def call(self, name: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]: ...


class HttpCadTools:
    def __init__(self, url: str, *, connect_timeout: float = 5.0) -> None:
        self.url = url
        self.connect_timeout = connect_timeout
        self._ids = itertools.count(1)

    def _rpc(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        body = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        try:
            response = httpx.post(
                self.url,
                json=body,
                headers=headers,
                timeout=httpx.Timeout(timeout, connect=self.connect_timeout),
            )
        except httpx.HTTPError as exc:
            raise CadToolUnavailable(f"cad-mcp at {self.url} did not answer {method}: {type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            raise CadToolUnavailable(f"cad-mcp answered {method} with HTTP {response.status_code}: {response.text[:300]}")
        message = _parse(response)
        if "error" in message:
            error = message["error"]
            raise CadToolError(f"cad-mcp refused {method}: {error.get('message', error)}")
        result = message.get("result")
        if not isinstance(result, dict):
            raise CadToolUnavailable(f"cad-mcp answered {method} without a result")
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._rpc("tools/list", {}, 30.0).get("tools", []))

    def call(self, name: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        result = self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout)
        if result.get("isError"):
            text = "\n".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
            raise CadToolError(text.strip() or f"tool {name} failed")
        structured = result.get("structuredContent")
        if not isinstance(structured, dict):
            raise CadToolUnavailable(f"tool {name} returned no structured content")
        return structured


def _parse(response: httpx.Response) -> dict[str, Any]:
    """The JSON-RPC message from a JSON body or from the `data:` lines of an SSE body."""
    text = response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        if not data:
            raise CadToolUnavailable("cad-mcp sent an event stream without data")
        text = data[-1]
    try:
        message = json.loads(text)
    except ValueError as exc:
        raise CadToolUnavailable(f"cad-mcp sent a body that is not JSON: {text[:200]}") from exc
    if not isinstance(message, dict):
        raise CadToolUnavailable("cad-mcp sent a JSON-RPC body that is not an object")
    return message


# ------------------------------------------------------------------ schemas


def resolve(schema: Any, defs: dict[str, Any]) -> Any:
    """`schema` with every local `$ref` replaced by its definition."""
    if isinstance(schema, dict):
        ref = schema.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            return resolve(defs[ref.removeprefix("#/$defs/")], defs)
        return {k: resolve(v, defs) for k, v in schema.items() if k != "$defs"}
    if isinstance(schema, list):
        return [resolve(v, defs) for v in schema]
    return schema


def section_schemas(tool: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The object-typed arguments of a tool (the spec sections it takes), with refs resolved."""
    schema = tool.get("inputSchema") or {}
    defs = schema.get("$defs", {})
    out: dict[str, dict[str, Any]] = {}
    for name, prop in (schema.get("properties") or {}).items():
        resolved = resolve(prop, defs)
        if resolved.get("type") == "object" and resolved.get("properties"):
            out[name] = resolved
    return out


def defaults_of(section: dict[str, Any]) -> dict[str, Any]:
    return {k: v["default"] for k, v in section.get("properties", {}).items() if "default" in v}
