"""Time to first byte: timed to the first byte of body content (not the
headers, pings or priming events), for every route, labeled by route and, for
MCP requests, method, tool and failure; only with telemetry on."""

import time

import httpx
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from conftest import AUTHORIZED, login
from fulcra_mcp.http_server import app as app_module
from fulcra_mcp.http_server import telemetry
from fulcra_mcp.http_server.first_byte import METRIC, FirstByteTiming, _carries_content
from fulcra_mcp.servers import all_servers
from fulcra_mcp.settings import settings

HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
TOOL_CALL = {
    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
    "params": {"name": "get_user_info", "arguments": {}},
}
TOOLS_LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}


@pytest.fixture
def reader(monkeypatch, tmp_path):
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(app_module, "configure_telemetry", lambda: telemetry.Telemetry(
        config={**telemetry.DISABLED, "meter_provider": meter_provider},
        providers=[meter_provider],
    ))
    monkeypatch.setattr(settings, "state_path", tmp_path)
    monkeypatch.setitem(AUTHORIZED, "timing", login("timing"))
    return reader


async def _request(*requests, authorized=True):
    """Send ``(method, path, json)`` requests; return the responses."""
    app = app_module.create(all_servers())
    headers = {**HEADERS, **({"Authorization": "Bearer timing"} if authorized else {})}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                          base_url="http://testserver", headers=headers) as client,
    ):
        return [await client.request(method, path, json=body) for method, path, body in requests]


def _points(reader):
    data = reader.get_metrics_data()
    return [
        point
        for resource in (data.resource_metrics if data else ())
        for scope in resource.scope_metrics
        for metric in scope.metrics if metric.name == METRIC
        for point in metric.data.data_points
    ]


async def test_a_tool_call_is_timed_to_its_result_not_its_headers(reader, fake_fulcra):
    def slow(*args, **kwargs):
        time.sleep(0.2)
        return {"userid": "u"}

    fake_fulcra.get_user_info.side_effect = slow
    [response] = await _request(("POST", "/mcp", TOOL_CALL))
    assert response.status_code == 200
    [point] = _points(reader)
    assert dict(point.attributes) == {
        "http.request.method": "POST",
        "http.route": "/mcp/",
        "http.response.status_code": 200,
        "mcp.method.name": "tools/call",
        "gen_ai.tool.name": "get_user_info",
    }
    assert point.count == 1 and point.sum >= 0.2


async def test_a_failing_tool_is_labeled_with_its_error(reader, fake_fulcra):
    fake_fulcra.get_user_info.side_effect = RuntimeError("upstream down")
    await _request(("POST", "/mcp", TOOL_CALL))
    [point] = _points(reader)
    assert point.attributes["gen_ai.tool.name"] == "get_user_info"
    assert point.attributes["error.type"] == "tool_error"


async def test_other_mcp_methods_have_no_tool_label(reader):
    await _request(("POST", "/openai/mcp", TOOLS_LIST))
    [point] = _points(reader)
    assert dict(point.attributes) == {
        "http.request.method": "POST",
        "http.route": "/openai/mcp/",
        "http.response.status_code": 200,
        "mcp.method.name": "tools/list",
    }


async def test_every_route_is_timed_by_its_template(reader):
    await _request(
        ("GET", "/files/download/some-expired-token", None),  # our route, with a parameter
        ("GET", "/.well-known/oauth-protected-resource/mcp", None),  # plain Starlette route
        ("GET", "/.well-known/oauth-authorization-server", None),  # FastMCP's mounted app
        ("GET", "/no/such/page", None),
    )
    routes = {(p.attributes.get("http.route"), p.attributes["http.response.status_code"])
              for p in _points(reader)}
    assert routes == {
        ("/files/download/{token}", 410),
        ("/.well-known/oauth-protected-resource/mcp", 200),
        ("/.well-known/oauth-authorization-server", 200),
        (None, 404),  # unmatched: no route, rather than the raw path
    }
    assert not any("mcp.method.name" in p.attributes for p in _points(reader))


async def test_a_response_without_content_is_not_timed(reader):
    """A 401 is only a challenge header: no content, so no time to it."""
    [response] = await _request(("POST", "/mcp", TOOLS_LIST), authorized=False)
    assert response.status_code == 401
    assert _points(reader) == []


async def test_off_without_telemetry(monkeypatch):
    monkeypatch.setattr(app_module, "configure_telemetry",
                        lambda: telemetry.Telemetry(config=dict(telemetry.DISABLED)))
    app = app_module.create(all_servers())
    assert all(m.cls is not FirstByteTiming for m in app.user_middleware)


def test_only_a_chunk_with_content_counts():
    assert _carries_content(b'{"jsonrpc":"2.0"}', event_stream=False)
    assert not _carries_content(b"", event_stream=False)
    assert _carries_content(b'event: message\r\ndata: {"jsonrpc":"2.0"}\r\n\r\n', event_stream=True)
    assert not _carries_content(b": ping\r\n\r\n", event_stream=True)
    assert not _carries_content(b"id: 1\r\ndata: \r\nretry: 1000\r\n\r\n", event_stream=True)
