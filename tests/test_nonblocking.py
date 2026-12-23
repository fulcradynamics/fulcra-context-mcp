"""Verify synchronous Fulcra API / disk I/O runs off the asyncio event loop."""

import asyncio
import inspect
import threading
from datetime import UTC, datetime, timedelta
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


# Tools that are async def. Each makes its fulcra-api calls on
# AsyncFulcraAPI (get_async_fulcra_object) and does its other blocking work
# with anyio.to_thread; see
# test_async_tools_do_their_blocking_work_off_the_event_loop and
# test_concurrent_async_tool_calls_overlap_on_the_event_loop.
ASYNC_TOOLS = {
    "upload_file_chunk", "start_file_upload",
    "get_user_info", "get_workouts", "get_time_series", "get_location",
    "get_calendar_events", "get_records", "get_groups", "join_group",
    "list_shares", "create_share", "list_webhooks", "get_webhook_events",
    "create_webhook", "update_webhook", "rotate_webhook_secret", "delete_webhook",
    "get_data_catalog", "search_agent_contacts",
    "get_sleep", "get_data_updates", "list_files", "delete_file", "restore_file",
    "archive_data_type", "restore_data_type", "create_data_type", "update_data_type",
    "delete_share", "leave_group", "create_group", "open_file_manager",
    "record_data", "delete_records",
    "send_agent_message", "send_agent_contact_message", "end_agent_contact",
    "set_contact_identifier", "set_contact_status", "prepare_agent_invitation",
    "create_agent_invitation", "accept_agent_invitation",
    "prepare_standing_agent_invitation", "match_agent_invitations",
    "get_fulcra_settings", "update_fulcra_settings", "get_contact_preferences",
    "set_contact_preferences",
}
# Resource templates that are async def, on the same terms.
ASYNC_TEMPLATES = {"contacts://threads/id-{peer}"}


@pytest.mark.parametrize("server", LEAF_SERVERS, ids=lambda s: s.name)
async def test_all_registered_tools_run_in_worker_threads(server):
    """Every registered tool must be a sync FunctionTool with run_in_thread=True
    so FastMCP dispatches it to the worker threadpool instead of blocking the
    event loop on synchronous fulcra-api calls, unless it's in ASYNC_TOOLS."""
    registered = await server.list_tools()
    assert registered
    offenders = []
    for tool in registered:
        if not isinstance(tool, FunctionTool):
            offenders.append(f"{tool.name}: unexpected type {type(tool).__name__}")
        elif tool.name in ASYNC_TOOLS:
            if not inspect.iscoroutinefunction(tool.fn):
                offenders.append(f"{tool.name}: listed in ASYNC_TOOLS but sync")
        elif inspect.iscoroutinefunction(tool.fn):
            offenders.append(f"{tool.name}: async def")
        elif not tool.run_in_thread:
            offenders.append(f"{tool.name}: run_in_thread=False")
    assert offenders == []


async def test_async_tools_do_their_blocking_work_off_the_event_loop(fake_fulcra, monkeypatch, tmp_path):
    """upload_file_chunk reads and writes its upload record in a worker thread,
    sends the chunk with the async storage client, and never builds the sync
    Fulcra client on the event loop."""
    import base64

    import httpx

    from fulcra_mcp import file_transfer as ft
    from fulcra_mcp.settings import settings

    monkeypatch.setattr(settings, "state_path", tmp_path)

    loop_thread = threading.get_ident()
    seen = {}
    for name in ("_load_record", "_save_record"):
        original = getattr(ft, name)

        def tracked(*args, _original=original, _name=name):
            seen.setdefault(_name, set()).add(threading.get_ident())
            return _original(*args)

        monkeypatch.setattr(ft, name, tracked)

    def storage(request):
        seen.setdefault("put", set()).add(threading.get_ident())
        return httpx.Response(200)

    monkeypatch.setattr(ft, "STORAGE_TRANSPORT", httpx.MockTransport(storage))
    fake_fulcra.fulcra_api.return_value = b'{"url": "https://storage.example/u", "file": {}}'

    async with Client(mcp) as client:
        started = (await client.call_tool("start_file_upload", {"path": "/a.txt", "size": 3})).structured_content
        real_get_fulcra = tools.get_fulcra_object

        def not_on_the_loop():
            assert threading.get_ident() != loop_thread, "sync Fulcra client used on the event loop"
            return real_get_fulcra()

        monkeypatch.setattr(tools, "get_fulcra_object", not_on_the_loop)
        done = (await client.call_tool("upload_file_chunk", {
            "upload_id": started["upload_id"], "offset": 0, "data": base64.b64encode(b"abc").decode(),
        })).structured_content

    assert done["done"]
    assert seen["put"] == {loop_thread}  # async: no worker thread waits on storage
    assert loop_thread not in seen["_load_record"] | seen["_save_record"]


@pytest.mark.parametrize("server", LEAF_SERVERS, ids=lambda s: s.name)
async def test_all_registered_resources_and_templates_are_sync(server):
    """Sync resource and template handlers are dispatched to the worker
    threadpool by FastMCP; async ones are listed in ASYNC_TEMPLATES."""
    offenders = []
    for res in await server.list_resources():
        fn = getattr(res, "fn", None)
        if fn is not None and inspect.iscoroutinefunction(fn):
            offenders.append(f"resource {res.uri}: async def")
    for tmpl in await server.list_resource_templates():
        fn = getattr(tmpl, "fn", None)
        is_async = fn is not None and inspect.iscoroutinefunction(fn)
        if is_async != (tmpl.uri_template in ASYNC_TEMPLATES):
            offenders.append(f"template {tmpl.uri_template}: {'async' if is_async else 'sync'} def")
    assert offenders == []


async def test_concurrent_tool_calls_overlap_and_do_not_block_event_loop(fake_fulcra):
    """Two concurrent blocking FulcraAPI calls must run in parallel worker
    threads while the asyncio event loop stays responsive."""
    loop_thread = threading.get_ident()
    barrier = threading.Barrier(2, timeout=2.0)
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    threads_seen = []

    def blocking_listing(*args, **kwargs):
        threads_seen.append(threading.get_ident())
        loop.call_soon_threadsafe(entered.set)
        # Deadlocks if the two calls serialize on the event loop thread.
        barrier.wait()
        return []

    fake_fulcra.files.resolve.side_effect = blocking_listing

    async def heartbeat():
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        return threading.get_ident()

    async with Client(mcp) as client:
        r1, r2, hb_thread = await asyncio.gather(
            client.call_tool("read_file", {"path": "/a.txt"}),
            client.call_tool("read_file", {"path": "/a.txt"}),
            heartbeat(),
        )

    assert hb_thread == loop_thread
    assert len(threads_seen) == 2
    assert all(tid != loop_thread for tid in threads_seen)
    assert len(set(threads_seen)) == 2
    assert not r1.is_error and not r2.is_error


async def test_concurrent_async_tool_calls_overlap_on_the_event_loop(fake_fulcra):
    """Async tools wait on the loop, not a worker thread: two get_user_info
    calls are in flight at once (each waits for the other to start)."""
    loop_thread = threading.get_ident()
    started = [asyncio.Event(), asyncio.Event()]
    threads_seen = []

    def user_info():
        threads_seen.append(threading.get_ident())
        mine = started[len(threads_seen) - 1]
        mine.set()

        async def answer():
            # Times out if the calls run one after the other.
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started)), timeout=2.0)
            return {"timezone": "America/New_York"}

        return answer()

    fake_fulcra.user.info.side_effect = user_info

    async with Client(mcp) as client:
        r1, r2 = await asyncio.gather(
            client.call_tool("get_user_info", {}),
            client.call_tool("get_user_info", {}),
        )

    assert threads_seen == [loop_thread, loop_thread]
    assert "America/New_York" in r1.content[0].text
    assert "America/New_York" in r2.content[0].text


async def test_get_fulcra_object_runs_off_the_event_loop(monkeypatch):
    """Credential lookup and up-front token refresh inside get_fulcra_object
    must also run on the worker thread, not the event loop."""
    loop_thread = threading.get_ident()
    seen = []

    fake = MagicMock()
    fake.files.resolve.return_value = []

    def tracking_get_fulcra():
        seen.append(threading.get_ident())
        return fake

    monkeypatch.setattr(tools, "get_fulcra_object", tracking_get_fulcra)

    async with Client(mcp) as client:
        await client.call_tool("read_file", {"path": "/a.txt"})

    assert len(seen) == 1
    assert seen[0] != loop_thread


async def test_get_async_fulcra_object_reads_stdio_credentials_off_the_event_loop(monkeypatch):
    """Locally, the async client's credentials come from the credentials file
    (and maybe a refresh), read in a worker thread, as for sync tools."""
    from fulcra_api.client import AsyncFulcraAPI

    from fulcra_mcp import credentials

    loop_thread = threading.get_ident()
    seen = []
    creds = FulcraCredentials(
        access_token="stdio-token",
        access_token_expiration=datetime.now(UTC) + timedelta(hours=1),
    )

    def tracking_stdio_fulcra():
        seen.append(threading.get_ident())
        return MagicMock(fulcra_credentials=creds)

    monkeypatch.setattr(credentials, "_stdio_fulcra", tracking_stdio_fulcra)

    api = await credentials.get_async_fulcra_object()

    assert len(seen) == 1 and seen[0] != loop_thread
    assert isinstance(api, AsyncFulcraAPI)
    assert api.fulcra_credentials is creds
    assert api.credentials_store is not None  # a later refresh is saved for the CLI
    assert api.http_client is credentials.async_http_client()


async def test_file_manager_and_mentions_await_on_the_event_loop(fake_fulcra, app_capabilities):
    """open_file_manager and search_agent_contacts are async (on
    AsyncFulcraAPI): their API calls are awaited on the loop."""
    loop_thread = threading.get_ident()
    seen = {}

    def track_files(*args, **kwargs):
        seen["files"] = threading.get_ident()
        return {"folders": [], "files": []}

    def track_catalog(*args, **kwargs):
        seen["catalog"] = threading.get_ident()
        return []

    fake_fulcra.files.list.side_effect = track_files
    fake_fulcra.catalog.list.side_effect = track_catalog
    fake_fulcra.shares.list_outgoing.return_value = []
    fake_fulcra.shares.list_incoming.return_value = []
    fake_fulcra.get_fulcra_userid.return_value = "own-id"

    async with Client(mcp) as client:
        await client.call_tool("open_file_manager", {"path": "/"})
        await client.call_tool("search_agent_contacts", {"query": ""})

    assert seen["files"] == loop_thread
    assert seen["catalog"] == loop_thread
