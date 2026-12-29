"""
MCP Server for Prometheux.

Creates a low-level MCP server that dynamically proxies tools from JarvisPy.
Tools are discovered at runtime via ``tools/list`` and all ``tools/call``
requests are forwarded transparently — no hard-coded tool definitions needed.

Tools are forwarded whole — title, annotations and ``_meta`` included — and so
are their results, ``_meta``, ``structuredContent`` and ``isError`` included. When
JarvisPy announces resources (the MCP Apps views: interactive UIs a tool links
to through ``_meta.ui.resourceUri``), ``resources/list`` and ``resources/read``
are forwarded too, so a host that renders MCP Apps can show them.

JarvisPy's ``initialize`` instructions are forwarded too: they carry the same
context block the embedded Prometheux assistant has in its system prompt (how
context reaches the model, the skills index, the user's standing rules), so a
host that surfaces server instructions governs this client by the same rules.
Hosts that drop instructions can call the ``get_session_context`` tool instead.

Runs with stdio transport for Claude Desktop integration.

Copyright (C) Prometheux Limited. All rights reserved.
"""

import base64
import json
import sys
from typing import Any, Optional

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.stdio import stdio_server

from .config import Settings
from .client import PrometheuxClient, PrometheuxError


_settings: Settings | None = None
_client: PrometheuxClient | None = None
_cached_tools: Optional[list[types.Tool]] = None


def _get_client() -> PrometheuxClient:
    global _client, _settings
    if _client is None:
        if _settings is None:
            raise RuntimeError("Server not initialized. Call create_server() first.")
        _client = PrometheuxClient(_settings)
    return _client


def _to_call_tool_result(rpc_result: dict[str, Any]) -> types.CallToolResult:
    """Convert a ``tools/call`` RPC result into a CallToolResult, as sent.

    ``_meta`` and ``structuredContent`` can carry the data an MCP App's view
    renders and ``isError`` marks a failed call; all pass through untouched. A
    result without a content list is sent as its JSON, as before.
    """
    content = rpc_result.get("content", [])
    if content and isinstance(content, list):
        return types.CallToolResult.model_validate({
            "content": content,
            "_meta": rpc_result.get("_meta"),
            "structuredContent": rpc_result.get("structuredContent"),
            "isError": bool(rpc_result.get("isError", False)),
        })
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(rpc_result, indent=2))],
    )


def _to_tool(t: dict[str, Any]) -> types.Tool:
    """A ``tools/list`` entry as a Tool, keeping every field JarvisPy sent."""
    return types.Tool.model_validate({
        **t,
        "description": t.get("description", ""),
        "inputSchema": t.get("inputSchema") or {"type": "object", "properties": {}},
    })


def _to_read_contents(rpc_result: dict[str, Any]) -> list[ReadResourceContents]:
    """A ``resources/read`` RPC result as ReadResourceContents, ``_meta`` kept."""
    out: list[ReadResourceContents] = []
    for c in rpc_result.get("contents", []):
        data: str | bytes = c["text"] if "text" in c else base64.b64decode(c.get("blob", ""))
        out.append(ReadResourceContents(content=data, mime_type=c.get("mimeType"), meta=c.get("_meta")))
    return out


def register_resource_handlers(server: Server, settings: Settings) -> None:
    """Forward ``resources/list`` and ``resources/read`` to JarvisPy.

    Registering them is what makes the server announce the resources
    capability, so this runs only when JarvisPy announced it.
    """

    @server.list_resources()
    async def handle_list_resources() -> list[types.Resource]:
        # Not cached: the list is short and a cache would hide new views.
        result = await _get_client().rpc("resources/list", {})
        return [types.Resource.model_validate(r) for r in result.get("resources", [])]

    @server.read_resource()
    async def handle_read_resource(uri: Any) -> list[ReadResourceContents]:
        if settings.debug:
            print(f"resources/read → {uri}", file=sys.stderr)
        result = await _get_client().rpc("resources/read", {"uri": str(uri)})
        return _to_read_contents(result)


def create_server(settings: Settings) -> Server:
    """
    Create and configure the MCP server.

    Returns a ``mcp.server.lowlevel.Server`` that proxies all tool
    traffic to JarvisPy.
    """
    global _settings
    _settings = settings

    server = Server("prometheux")

    @server.list_tools()
    async def handle_list_tools() -> list[types.Tool]:
        global _cached_tools
        if _cached_tools is not None:
            return _cached_tools

        client = _get_client()
        result = await client.rpc("tools/list", {})

        tools = [_to_tool(t) for t in result.get("tools", [])]

        _cached_tools = tools
        if settings.debug:
            print(f"Cached {len(tools)} tools from JarvisPy", file=sys.stderr)
        return tools

    @server.call_tool()
    async def handle_call_tool(
        name: str, arguments: dict | None = None,
    ) -> list[types.TextContent] | types.CallToolResult:
        if settings.debug:
            print(f"tools/call → {name}", file=sys.stderr)

        client = _get_client()
        call_args = arguments or {}

        timeout = 1800.0 if name == "run_concept" else 120.0

        try:
            result = await client.rpc(
                "tools/call",
                {"name": name, "arguments": call_args},
                timeout=timeout,
            )
        except PrometheuxError as exc:
            if settings.debug:
                print(f"tools/call ← {name} FAILED: {exc}", file=sys.stderr)
            return [types.TextContent(
                type="text",
                text=json.dumps({"error": str(exc)}),
            )]

        call_result = _to_call_tool_result(result)
        if settings.debug:
            print(
                f"tools/call ← {name} succeeded ({len(call_result.content)} content items)",
                file=sys.stderr,
            )
        return call_result

    return server


# JarvisPy renders the instructions per caller (the user's rules are fetched
# from the database), so a slow backend must not stall the host's handshake:
# past this budget the client starts without instructions and the model can
# still fetch the block through get_session_context.
_INSTRUCTIONS_TIMEOUT = 10.0


async def fetch_instructions(settings: Settings) -> Optional[str]:
    """Ask JarvisPy for its ``initialize`` instructions; None if unavailable."""
    return _instructions_of(await fetch_handshake(settings), settings)


def _instructions_of(result: Optional[dict[str, Any]], settings: Settings) -> Optional[str]:
    if result is None:
        return None
    instructions = result.get("instructions")
    if settings.debug:
        print(
            f"initialize ← {len(instructions or '')} chars of instructions",
            file=sys.stderr,
        )
    return instructions or None


async def fetch_handshake(settings: Settings) -> Optional[dict[str, Any]]:
    """JarvisPy's ``initialize`` result; None if unavailable."""
    try:
        result = await _get_client().rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "prometheux-mcp", "version": _package_version()},
            },
            timeout=_INSTRUCTIONS_TIMEOUT,
        )
    except PrometheuxError as exc:
        if settings.debug:
            print(f"initialize ← no instructions: {exc}", file=sys.stderr)
        return None
    return result


def _package_version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:  # pragma: no cover — import cycle or missing metadata
        return "unknown"


async def _run_stdio(server: Server, settings: Settings):
    """Run the server with stdio transport."""
    # The host's own initialize request waits in the pipe while this runs; the
    # low-level Server reads ``instructions`` when it builds the handshake reply.
    handshake = await fetch_handshake(settings)
    server.instructions = _instructions_of(handshake, settings)
    if "resources" in ((handshake or {}).get("capabilities") or {}):
        register_resource_handlers(server, settings)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream,
            server.create_initialization_options(),
        )


def run_server(settings: Settings):
    """
    Run the MCP server with stdio transport.

    This function blocks and handles MCP messages until the client disconnects.
    """
    import asyncio

    server = create_server(settings)

    if settings.debug:
        print(f"MCP Server 'prometheux' starting...", file=sys.stderr)
        print(f"Connected to: {settings.base_url}", file=sys.stderr)

    asyncio.run(_run_stdio(server, settings))
