"""Tool-call logging: one structured line per call, never argument values."""

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from structlog.testing import capture_logs

from fulcra_mcp.main import mcp
from fulcra_mcp.tool_logging import ToolCallLogging


async def test_a_tool_call_logs_name_endpoint_timing_and_size(fake_fulcra):
    fake_fulcra.get_user_info.return_value = {"timezone": "America/New_York"}
    with capture_logs() as logs:
        async with Client(mcp) as client:
            await client.call_tool("get_user_info", {})
    [entry] = [e for e in logs if e["event"] == "tool_call"]
    assert entry["tool"] == "get_user_info"
    assert entry["endpoint"] == "default"
    assert entry["arguments"] == []
    assert entry["duration_ms"] >= 0
    assert entry["result_chars"] > 0


def _server():
    server = FastMCP("t")
    server.add_middleware(ToolCallLogging("test"))

    @server.tool
    def echo(secret: str, note: str = "") -> str:
        return secret

    @server.tool
    def refuse(secret: str) -> str:
        raise ToolError("not allowed")

    @server.tool
    def crash() -> str:
        raise RuntimeError("boom")

    return server


async def test_argument_values_are_never_logged():
    with capture_logs() as logs:
        async with Client(_server()) as client:
            await client.call_tool("echo", {"secret": "hunter2", "note": "x"})
    [entry] = [e for e in logs if e["event"] == "tool_call"]
    assert entry["arguments"] == ["note", "secret"]
    assert "hunter2" not in repr(logs)


async def test_a_tool_error_logs_a_refusal_without_a_traceback():
    with capture_logs() as logs:
        async with Client(_server()) as client:
            with pytest.raises(ToolError):
                await client.call_tool("refuse", {"secret": "hunter2"})
    [entry] = [e for e in logs if e["event"] == "tool_call_refused"]
    assert entry["log_level"] == "warning"
    assert entry["error_type"] == "ToolError"
    assert "exc_info" not in entry
    assert "hunter2" not in repr(logs)


async def test_an_unexpected_exception_logs_a_failure_naming_the_original_error():
    with capture_logs() as logs:
        async with Client(_server()) as client:
            with pytest.raises(ToolError):
                await client.call_tool("crash", {})
    [entry] = [e for e in logs if e["event"] == "tool_call_failed"]
    assert entry["log_level"] == "error"
    assert entry["error_type"] == "RuntimeError"
    assert entry["error"] == "boom"
    assert not [e for e in logs if e["event"] == "tool_call_refused"]
