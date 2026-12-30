"""The stdio proxy forwards what MCP Apps need: tool ``_meta``, the views
(``resources/list`` / ``resources/read``) and structured tool results."""

from types import SimpleNamespace

import pytest
from pytest_httpx import HTTPXMock

import mcp.types as types
from mcp.server.lowlevel.server import request_ctx

from prometheux_mcp import server as server_module
from prometheux_mcp.config import APPS_HEADER, Settings

MESSAGES = "https://api.prometheux.ai/jarvispy/test_org/test_user/mcp/messages"
VIEW = "ui://prometheux/table-view"
MIME = "text/html;profile=mcp-app"


@pytest.fixture
def settings():
    return Settings(
        url="https://api.prometheux.ai",
        token="test_token",
        username="test_user",
        organization="test_org",
    )


@pytest.fixture(autouse=True)
def fresh_state():
    server_module._client = None
    server_module._cached_tools = None
    yield
    server_module._client = None
    server_module._cached_tools = None


def _rpc_reply(result):
    return {"jsonrpc": "2.0", "id": 1, "result": result}


async def _handle(server, request):
    return (await server.request_handlers[type(request)](request)).root


TABLE_TOOL = {
    "name": "show_concept_table",
    "title": "Show concept table",
    "description": "Show rows.",
    "inputSchema": {"type": "object", "properties": {"concept_name": {"type": "string"}}},
    "annotations": {"readOnlyHint": True},
    "_meta": {"ui": {"resourceUri": VIEW}, "ui/resourceUri": VIEW},
}


@pytest.mark.asyncio
async def test_tools_keep_their_meta_title_and_annotations(settings, httpx_mock: HTTPXMock):
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({"tools": [TABLE_TOOL]}))
    server = server_module.create_server(settings)
    result = await _handle(server, types.ListToolsRequest(method="tools/list"))
    [tool] = result.tools
    assert tool.meta == {"ui": {"resourceUri": VIEW}, "ui/resourceUri": VIEW}
    assert tool.title == "Show concept table"
    assert tool.annotations.readOnlyHint is True
    assert tool.model_dump(by_alias=True, exclude_none=True)["_meta"]["ui"]["resourceUri"] == VIEW


@pytest.mark.asyncio
async def test_tool_results_keep_structured_content_and_is_error(settings, httpx_mock: HTTPXMock):
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({"tools": [TABLE_TOOL]}))
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({
        "content": [{"type": "text", "text": "Showing rows 1-2 of 2"}],
        "structuredContent": {"rows": [[1], [2]]},
    }))
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({
        "content": [{"type": "text", "text": "{\"error\": \"not found\"}"}],
        "structuredContent": {"error": "not found"},
        "isError": True,
    }))
    server = server_module.create_server(settings)
    await _handle(server, types.ListToolsRequest(method="tools/list"))

    def call():
        return types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(
            name="show_concept_table", arguments={"concept_name": "c"}))

    ok = await _handle(server, call())
    assert ok.structuredContent == {"rows": [[1], [2]]} and not ok.isError
    assert ok.content[0].text == "Showing rows 1-2 of 2"
    bad = await _handle(server, call())
    assert bad.isError and bad.structuredContent == {"error": "not found"}


@pytest.mark.asyncio
async def test_tool_results_keep_their_meta(settings, httpx_mock: HTTPXMock):
    meta = {"prometheux/view": {"view": "table", "rows": [[1], [2]]}}
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({"tools": [TABLE_TOOL]}))
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({
        "content": [{"type": "text", "text": "Showing rows 1-2 of 2"}], "_meta": meta}))
    server = server_module.create_server(settings)
    await _handle(server, types.ListToolsRequest(method="tools/list"))
    result = await _handle(server, types.CallToolRequest(
        method="tools/call", params=types.CallToolRequestParams(
            name="show_concept_table", arguments={"concept_name": "c"})))
    assert result.model_dump(by_alias=True, exclude_none=True)["_meta"] == meta


@pytest.mark.asyncio
async def test_plain_tool_results_are_unchanged(settings, httpx_mock: HTTPXMock):
    tool = {"name": "list_ontologies", "inputSchema": {"type": "object", "properties": {}}}
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({"tools": [tool]}))
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({
        "content": [{"type": "text", "text": "{\"success\": true}"}]}))
    server = server_module.create_server(settings)
    await _handle(server, types.ListToolsRequest(method="tools/list"))
    result = await _handle(server, types.CallToolRequest(
        method="tools/call", params=types.CallToolRequestParams(name="list_ontologies", arguments={})))
    assert [c.text for c in result.content] == ["{\"success\": true}"]
    assert result.structuredContent is None and not result.isError


@pytest.mark.asyncio
async def test_views_are_forwarded_when_jarvispy_announces_resources(settings, httpx_mock: HTTPXMock):
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({
        "protocolVersion": "2024-11-05",
        "capabilities": {"tools": {}, "resources": {}},
        "instructions": "rules",
    }))
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({"resources": [
        {"uri": VIEW, "name": "table_view", "mimeType": MIME, "_meta": {"ui": {"prefersBorder": True}}},
    ]}))
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({"contents": [
        {"uri": VIEW, "mimeType": MIME, "text": "<!doctype html>", "_meta": {"ui": {"prefersBorder": True}}},
    ]}))

    server = server_module.create_server(settings)
    handshake = await server_module.fetch_handshake(settings)
    assert "resources" in handshake["capabilities"]
    server_module.register_resource_handlers(server, settings)
    assert server.create_initialization_options().capabilities.resources is not None

    listed = await _handle(server, types.ListResourcesRequest(method="resources/list"))
    assert [str(r.uri) for r in listed.resources] == [VIEW]
    assert listed.resources[0].mimeType == MIME

    read = await _handle(server, types.ReadResourceRequest(
        method="resources/read", params=types.ReadResourceRequestParams(uri=VIEW)))
    [content] = read.contents
    assert content.text == "<!doctype html>" and content.mimeType == MIME
    assert content.meta == {"ui": {"prefersBorder": True}}
    sent = httpx_mock.get_requests()[-1].content
    assert b"resources/read" in sent and VIEW.encode() in sent


@pytest.mark.asyncio
async def test_no_resources_capability_without_registration(settings):
    server = server_module.create_server(settings)
    assert server.create_initialization_options().capabilities.resources is None


UI = "io.modelcontextprotocol/ui"


@pytest.mark.parametrize("capabilities, header", [
    ({"extensions": {UI: {"mimeTypes": [MIME]}}}, "on"),
    ({"extensions": {UI: {"mimeTypes": ["text/other"]}}}, None),
    ({"extensions": {UI: {}}}, None),
    ({}, None),
])
@pytest.mark.asyncio
async def test_jarvispy_is_told_whether_the_host_draws_views(
    settings, httpx_mock: HTTPXMock, capabilities, header,
):
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({"capabilities": {"tools": {}, "resources": {}}}))
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({"tools": [TABLE_TOOL]}))
    httpx_mock.add_response(url=MESSAGES, json=_rpc_reply({"resources": []}))
    server = server_module.create_server(settings)
    await server_module.fetch_handshake(settings)
    server_module.register_resource_handlers(server, settings)

    host = SimpleNamespace(capabilities=types.ClientCapabilities.model_validate(capabilities))
    token = request_ctx.set(SimpleNamespace(session=SimpleNamespace(client_params=host)))
    try:
        await _handle(server, types.ListToolsRequest(method="tools/list"))
        await _handle(server, types.ListResourcesRequest(method="resources/list"))
    finally:
        request_ctx.reset(token)
    # The handshake, sent before the host has said anything, asks whether there are views.
    assert [r.headers.get(APPS_HEADER) for r in httpx_mock.get_requests()] == ["on", header, header]
