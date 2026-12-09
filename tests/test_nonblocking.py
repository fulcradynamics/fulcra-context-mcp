"""Verify synchronous Fulcra API / disk I/O runs off the asyncio event loop."""

import asyncio
import inspect
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from fastmcp import Client
from fastmcp.tools.function_tool import FunctionTool
from fulcra_api.credentials import FulcraCredentials

from fulcra_mcp import tools
from fulcra_mcp.apps import app_mcp
from fulcra_mcp.fulcra_settings import settings_mcp
from fulcra_mcp.servers import all_servers
mcp = all_servers()["fulcra"]
from fulcra_mcp.mentions import mentions_mcp
from fulcra_mcp.servers.openai import openai_tools
from fulcra_mcp.tools import tools_mcp

LEAF_SERVERS = [tools_mcp, openai_tools, app_mcp, mentions_mcp, settings_mcp]


@pytest.mark.parametrize("server", LEAF_SERVERS, ids=lambda s: s.name)
async def test_all_registered_tools_run_in_worker_threads(server):
    """Every registered tool must be a sync FunctionTool with run_in_thread=True
    so FastMCP dispatches it to the worker threadpool instead of blocking the
    event loop on synchronous fulcra-api calls."""
    registered = await server.list_tools()
    assert registered
    offenders = []
    for tool in registered:
        if not isinstance(tool, FunctionTool):
            offenders.append(f"{tool.name}: unexpected type {type(tool).__name__}")
        elif inspect.iscoroutinefunction(tool.fn):
            offenders.append(f"{tool.name}: async def")
        elif not tool.run_in_thread:
            offenders.append(f"{tool.name}: run_in_thread=False")
    assert offenders == []


@pytest.mark.parametrize("server", LEAF_SERVERS, ids=lambda s: s.name)
async def test_all_registered_resources_and_templates_are_sync(server):
    """Sync resource and template handlers are dispatched to the worker
    threadpool by FastMCP."""
    offenders = []
    for res in await server.list_resources():
        fn = getattr(res, "fn", None)
        if fn is not None and inspect.iscoroutinefunction(fn):
            offenders.append(f"resource {res.uri}: async def")
    for tmpl in await server.list_resource_templates():
        fn = getattr(tmpl, "fn", None)
        if fn is not None and inspect.iscoroutinefunction(fn):
            offenders.append(f"template {tmpl.uri_template}: async def")
    assert offenders == []


async def test_concurrent_tool_calls_overlap_and_do_not_block_event_loop(fake_fulcra):
    """Two concurrent blocking FulcraAPI calls must run in parallel worker
    threads while the asyncio event loop stays responsive."""
    loop_thread = threading.get_ident()
    barrier = threading.Barrier(2, timeout=2.0)
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    threads_seen = []

    def blocking_user_info():
        threads_seen.append(threading.get_ident())
        loop.call_soon_threadsafe(entered.set)
        # Deadlocks if the two calls serialize on the event loop thread.
        barrier.wait()
        return {"timezone": "America/New_York"}

    fake_fulcra.get_user_info.side_effect = blocking_user_info

    async def heartbeat():
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        return threading.get_ident()

    async with Client(mcp) as client:
        r1, r2, hb_thread = await asyncio.gather(
            client.call_tool("get_user_info", {}),
            client.call_tool("get_user_info", {}),
            heartbeat(),
        )

    assert hb_thread == loop_thread
    assert len(threads_seen) == 2
    assert all(tid != loop_thread for tid in threads_seen)
    assert len(set(threads_seen)) == 2
    assert "America/New_York" in r1.content[0].text
    assert "America/New_York" in r2.content[0].text


async def test_get_fulcra_object_runs_off_the_event_loop(monkeypatch):
    """Credential lookup and up-front token refresh inside get_fulcra_object
    must also run on the worker thread, not the event loop."""
    loop_thread = threading.get_ident()
    seen = []

    fake = MagicMock()
    fake.get_user_info.return_value = {"timezone": "UTC"}

    def tracking_get_fulcra():
        seen.append(threading.get_ident())
        return fake

    monkeypatch.setattr(tools, "get_fulcra_object", tracking_get_fulcra)

    async with Client(mcp) as client:
        await client.call_tool("get_user_info", {})

    assert len(seen) == 1
    assert seen[0] != loop_thread


async def test_file_manager_and_mentions_run_off_the_event_loop(fake_fulcra, app_capabilities):
    """open_file_manager and search_agent_contacts both execute off the event loop."""
    loop_thread = threading.get_ident()
    seen = {}

    def track_files(*args, **kwargs):
        seen["files"] = threading.get_ident()
        return {"folders": [], "files": []}

    def track_catalog(*args, **kwargs):
        seen["catalog"] = threading.get_ident()
        return []

    fake_fulcra.list_files.side_effect = track_files
    fake_fulcra.v1_catalog.side_effect = track_catalog
    fake_fulcra.get_datashares.return_value = []
    fake_fulcra.get_shared_datasets.return_value = []
    fake_fulcra.get_fulcra_userid.return_value = "own-id"

    async with Client(mcp) as client:
        await client.call_tool("open_file_manager", {"path": "/"})
        await client.call_tool("search_agent_contacts", {"query": ""})

    assert seen["files"] != loop_thread
    assert seen["catalog"] != loop_thread
