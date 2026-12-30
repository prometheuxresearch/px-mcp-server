"""
MCP Server for Prometheux.

Creates a low-level MCP server that dynamically proxies tools from JarvisPy.
Tools are discovered at runtime via ``tools/list`` and all ``tools/call``
requests are forwarded transparently — no hard-coded tool definitions needed.

Tools are forwarded whole — title, annotations and ``_meta`` included — and so
are their results, ``_meta``, ``structuredContent`` and ``isError`` included. When
JarvisPy announces resources (the MCP Apps views: interactive UIs a tool links
to through ``_meta.ui.resourceUri``), ``resources/list`` and ``resources/read``
are forwarded too, so a host that renders MCP Apps can show them. JarvisPy
offers the views only when told the host renders them, which the host declares
in its ``initialize`` capabilities.

JarvisPy's ``initialize`` instructions are forwarded too: they carry the same
context block the embedded Prometheux assistant has in its system prompt (how
context reaches the model, the skills index, the user's standing rules), so a
host that surfaces server instructions governs this client by the same rules.
Hosts that drop instructions can call the ``get_session_context`` tool instead.

With ``--surface gateway`` JarvisPy lists ``describe``, ``call`` and ``write``
instead of every tool, and asks the user before writes: a call it stops for
approval is put to the user through MCP elicitation and sent again with their
decision. A host without elicitation passes JarvisPy's answer to the model,
which sends the user to the approvals page in Prometheux.

Runs with stdio transport for Claude Desktop integration.

Copyright (C) Prometheux Limited. All rights reserved.
"""

import base64
import json
import sys
import time
from typing import Any, Optional

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError

from .config import Settings
from .client import PrometheuxClient, PrometheuxError


_settings: Settings | None = None
_client: PrometheuxClient | None = None
_cached_tools: Optional[list[types.Tool]] = None

# JarvisPy marks a tool that can run for minutes with this `_meta` key, and the
# gateway's `call` and `write` list the long-running tools they run under the
# second one. Older JarvisPy builds advertise neither, hence the fallback.
_LONG_RUNNING_META_KEY = "prometheux/long_running"
_LONG_RUNNING_TOOLS_META_KEY = "prometheux/long_running_tools"
_FALLBACK_LONG_RUNNING = frozenset({"run_concept"})
_LONG_RUNNING_TIMEOUT = 1800.0
_CALL_TIMEOUT = 120.0

# How a host says in ``initialize`` that it draws MCP Apps views.
_UI_EXTENSION = "io.modelcontextprotocol/ui"
_APP_MIME_TYPE = "text/html;profile=mcp-app"

# A call the platform stopped for the user's approval is sent again with their
# decision under these `_meta` keys.
META_APPROVED = "prometheux/approved"
META_ALWAYS = "prometheux/always"
META_DENIED = "prometheux/denied"
ONCE, ALWAYS, DENY = "once", "always", "deny"
_CHOICE_TITLES = {ONCE: "Allow once", ALWAYS: "Always allow", DENY: "Deny"}

_UNANSWERED_MESSAGE = (
    "Nothing was done: the user did not answer the approval question in time, "
    "so it was withdrawn. Ask the user in chat whether to go ahead; when they "
    "say yes, repeat this exact call and they are asked again."
)


def _get_client() -> PrometheuxClient:
    global _client, _settings
    if _client is None:
        if _settings is None:
            raise RuntimeError("Server not initialized. Call create_server() first.")
        _client = PrometheuxClient(_settings)
    return _client


def draws_apps(capabilities: Any) -> bool:
    """Whether a host's ``initialize`` capabilities say it draws MCP Apps."""
    extensions = getattr(capabilities, "extensions", None)
    ui = extensions.get(_UI_EXTENSION) if isinstance(extensions, dict) else None
    return isinstance(ui, dict) and _APP_MIME_TYPE in (ui.get("mimeTypes") or ())


def _client_for(server: Server) -> PrometheuxClient:
    """The client, told whether the host of the current request draws views."""
    client = _get_client()
    try:
        host = server.request_context.session.client_params
    except LookupError:
        host = None
    client.draws_apps = draws_apps(host.capabilities if host else None)
    return client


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
        result = await _client_for(server).rpc("resources/list", {})
        return [types.Resource.model_validate(r) for r in result.get("resources", [])]

    @server.read_resource()
    async def handle_read_resource(uri: Any) -> list[ReadResourceContents]:
        if settings.debug:
            print(f"resources/read → {uri}", file=sys.stderr)
        result = await _client_for(server).rpc("resources/read", {"uri": str(uri)})
        return _to_read_contents(result)


def is_long_running(name: str, arguments: Optional[dict], tools: list[types.Tool]) -> bool:
    """Whether a call may run for minutes: the tool is marked long-running, or it
    is the gateway's `call`/`write` running a tool that is."""
    inner = (arguments or {}).get("tool")
    tool = next((t for t in tools if t.name == name), None)
    if tool is None:
        return name in _FALLBACK_LONG_RUNNING or inner in _FALLBACK_LONG_RUNNING
    meta = tool.meta or {}
    if meta.get(_LONG_RUNNING_META_KEY):
        return True
    if isinstance(inner, str) and inner in (meta.get(_LONG_RUNNING_TOOLS_META_KEY) or ()):
        return True
    return name in _FALLBACK_LONG_RUNNING


def approval_of(rpc_result: dict[str, Any]) -> Optional[dict]:
    """The approval a `tools/call` result asks for, if JarvisPy stopped the call."""
    text = "".join(item.get("text", "") for item in rpc_result.get("content") or [])
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if not isinstance(value, dict) or not value.get("needs_approval"):
        return None
    approval = value.get("approval")
    return approval if isinstance(approval, dict) and approval.get("id") else None


def decision_schema(persistable: bool) -> dict:
    """The form put to the user: "Always allow" only for a tool that may be."""
    choices = [ONCE, ALWAYS, DENY] if persistable else [ONCE, DENY]
    return {
        "type": "object",
        "properties": {"decision": {
            "type": "string",
            "title": "Decision",
            "enum": choices,
            "enumNames": [_CHOICE_TITLES[c] for c in choices],
        }},
        "required": ["decision"],
    }


def decision_of(answer: types.ElicitResult, persistable: bool) -> str:
    """What the user chose; anything but an accepted, valid choice is a no."""
    if answer.action != "accept":
        return DENY
    decision = (answer.content or {}).get("decision")
    if decision == ALWAYS and not persistable:
        return DENY
    return decision if decision in (ONCE, ALWAYS, DENY) else DENY


def unanswered(stopped: dict[str, Any]) -> dict[str, Any]:
    """JarvisPy's result for a call whose question was withdrawn unanswered,
    with a message that says so: the request stays open in Prometheux."""
    text = "".join(item.get("text", "") for item in stopped.get("content") or [])
    value = {**json.loads(text), "message": _UNANSWERED_MESSAGE}
    return {**stopped, "content": [{"type": "text", "text": json.dumps(value)}]}


def decision_meta(approval_id: str, decision: str) -> dict:
    """The `_meta` that carries the user's decision back to JarvisPy."""
    if decision == DENY:
        return {META_DENIED: approval_id}
    if decision == ALWAYS:
        return {META_APPROVED: approval_id, META_ALWAYS: True}
    return {META_APPROVED: approval_id}


async def _tools() -> list[types.Tool]:
    """JarvisPy's tool list, fetched once per process: stdio serves one user."""
    global _cached_tools
    if _cached_tools is None:
        result = await _get_client().rpc("tools/list", {})
        _cached_tools = [_to_tool(t) for t in result.get("tools", [])]
    return _cached_tools


async def _routing_tools() -> list[types.Tool]:
    """The tool list to route a call by, or none if it cannot be read: the call
    then gets the fallback timeout and reports its own failure."""
    try:
        return await _tools()
    except PrometheuxError:
        return []


def _can_elicit(server: Server) -> bool:
    client_params = server.request_context.session.client_params
    return bool(client_params and client_params.capabilities.elicitation is not None)


async def _ask_and_rerun(
    server: Server,
    params: dict[str, Any],
    approval: dict,
    stopped: dict[str, Any],
    timeout: float,
    answer_by: Optional[float],
) -> dict[str, Any]:
    """Put a call JarvisPy stopped for approval to the user, and send it again
    with their decision. A host without elicitation, one that fails to ask, and
    a question dismissed without a choice (``cancel``, which is also what a
    headless host answers) get JarvisPy's result as is: the request stays open,
    and the result tells the model where the user approves it. A question still
    unanswered at ``answer_by`` (a ``time.monotonic()`` reading) is withdrawn,
    and the model is told to ask the user in chat."""
    if not _can_elicit(server):
        return stopped
    persistable = bool(approval.get("persistable"))
    ctx = server.request_context
    session = ctx.session
    wait = None if answer_by is None else max(answer_by - time.monotonic(), 0.0)
    # The session numbers the question before its first await, so this is its id.
    question_id = getattr(session, "_request_id", None)
    try:
        with anyio.fail_after(wait):
            answer = await session.elicit(
                str(approval.get("question") or "Allow this Prometheux action?"),
                decision_schema(persistable),
                related_request_id=ctx.request_id,
            )
    except TimeoutError:
        await _withdraw(session, question_id)
        return unanswered(stopped)
    except McpError:
        return stopped
    if _settings and _settings.debug:
        print(f"elicitation ← {answer.action}", file=sys.stderr)
    if answer.action == "cancel":
        return stopped
    decided = {**params, "_meta": decision_meta(approval["id"], decision_of(answer, persistable))}
    return await _get_client().rpc("tools/call", decided, timeout=timeout)


async def _withdraw(session: Any, question_id: Any) -> None:
    """Take an unanswered question back from the host, so the user cannot
    answer it once nobody waits for it. A host that ignores this keeps it open."""
    if not isinstance(question_id, int):
        return
    try:
        await session.send_notification(types.ServerNotification(types.CancelledNotification(
            params=types.CancelledNotificationParams(
                requestId=question_id, reason="The question was not answered in time.",
            ),
        )))
    except Exception as exc:  # the call's result matters more than this notice
        if _settings and _settings.debug:
            print(f"elicitation withdrawal failed: {exc}", file=sys.stderr)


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
        _client_for(server)
        tools = await _tools()
        if settings.debug:
            print(f"Listing {len(tools)} tools from JarvisPy", file=sys.stderr)
        return tools

    @server.call_tool()
    async def handle_call_tool(
        name: str, arguments: dict | None = None,
    ) -> list[types.TextContent] | types.CallToolResult:
        if settings.debug:
            print(f"tools/call → {name}", file=sys.stderr)

        started = time.monotonic()
        client = _client_for(server)
        params = {"name": name, "arguments": arguments or {}}
        long_running = is_long_running(name, arguments, await _routing_tools())
        timeout = _LONG_RUNNING_TIMEOUT if long_running else _CALL_TIMEOUT
        answer_by = started + settings.approval_timeout if settings.approval_timeout else None

        try:
            result = await client.rpc("tools/call", params, timeout=timeout)
            approval = approval_of(result)
            if approval is not None:
                result = await _ask_and_rerun(server, params, approval, result, timeout, answer_by)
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
    client = _get_client()
    # The host has not said yet what it draws, so ask as if it drew views: that
    # is how JarvisPy tells whether it has any. Each request then says for real.
    client.draws_apps = True
    try:
        result = await client.rpc(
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
