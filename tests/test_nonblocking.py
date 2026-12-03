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
from fulcra_mcp.main import mcp
from fulcra_mcp.mentions import mentions_mcp
from fulcra_mcp.openai_endpoint import openai_tools
from fulcra_mcp.provider import FulcraOAuthProvider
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


async def test_oauth_handle_callback_offloads_token_exchange(tmp_path, monkeypatch):
    """OAuthProvider.handle_callback must offload Auth0 code exchange so
    a slow Auth0 response does not block other MCP requests."""
    from fulcra_mcp.settings import settings

    monkeypatch.setattr(settings, "state_path", tmp_path)
    provider = FulcraOAuthProvider(issuer_url="https://example.test")
    provider.state_mapping["st-1"] = {
        "callback_url": "https://example.test/callback",
        "redirect_uri": "https://client.test/cb",
        "code_challenge": "challenge",
        "redirect_uri_provided_explicitly": "True",
        "client_id": "client-1",
    }

    loop_thread = threading.get_ident()
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    exchange_threads = []

    class FakeAPI:
        def __init__(self, **kwargs):
            self.fulcra_credentials = None

        def authorize_with_authorization_code(self, code, redirect_uri):
            exchange_threads.append(threading.get_ident())
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=2.0)
            self.fulcra_credentials = FulcraCredentials(
                access_token="tok",
                access_token_expiration=datetime.now(timezone.utc) + timedelta(hours=1),
                refresh_token="ref",
            )

    monkeypatch.setattr("fulcra_mcp.provider.FulcraAPI", FakeAPI)

    async def concurrent_task():
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        release.set()
        return "loop-responsive"

    redirect, status = await asyncio.gather(
        provider.handle_callback("auth-code", "st-1"),
        concurrent_task(),
    )

    assert status == "loop-responsive"
    assert redirect.startswith("https://client.test/cb?")
    assert len(exchange_threads) == 1
    assert exchange_threads[0] != loop_thread


def test_load_grant_returns_single_credentials_object_under_concurrency(tmp_path, monkeypatch):
    """Concurrent worker threads loading the same cold grant must share one
    FulcraCredentials instance."""
    from fulcra_mcp.settings import settings

    monkeypatch.setattr(settings, "state_path", tmp_path)
    provider = FulcraOAuthProvider(issuer_url="https://example.test")
    creds = FulcraCredentials(
        access_token="tok",
        access_token_expiration=datetime.now(timezone.utc) + timedelta(hours=1),
        refresh_token="ref",
    )
    grant_id = provider._new_grant(creds)
    # Simulate cold in-memory cache (e.g. fresh process after restart).
    provider.grant_credentials.clear()

    barrier = threading.Barrier(4, timeout=2.0)
    results = []

    def load():
        barrier.wait()
        results.append(provider._load_grant(grant_id))

    workers = [threading.Thread(target=load) for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=5.0)

    assert len(results) == 4
    assert all(r is not None for r in results)
    assert len({id(r) for r in results}) == 1


async def test_concurrent_refresh_exchange_replays_same_tokens_and_preserves_grant(
    tmp_path, monkeypatch
):
    """Two simultaneous refreshes of the same MCP refresh token must be
    serialized so the second replays the first's replacement rather than
    issuing a grant-less token."""
    from mcp.shared.auth import OAuthClientInformationFull
    from fulcra_mcp.settings import settings

    monkeypatch.setattr(settings, "state_path", tmp_path)
    provider = FulcraOAuthProvider(issuer_url="https://example.test")
    creds = FulcraCredentials(
        access_token="tok",
        access_token_expiration=datetime.now(timezone.utc) + timedelta(hours=1),
        refresh_token="ref",
    )
    grant_id = provider._new_grant(creds)
    initial = provider._issue_tokens("client-1", ["openid"], grant_id)
    client = OAuthClientInformationFull(
        client_id="client-1", redirect_uris=["https://client.test/cb"]
    )
    refresh_obj = await provider.load_refresh_token(client, initial.refresh_token)
    assert refresh_obj is not None

    r1, r2 = await asyncio.gather(
        provider.exchange_refresh_token(client, refresh_obj, ["openid"]),
        provider.exchange_refresh_token(client, refresh_obj, ["openid"]),
    )

    assert r1.access_token == r2.access_token
    assert r1.refresh_token == r2.refresh_token
    assert provider.credentials_for_token(r1.access_token)[0] == grant_id
    # A rotated token needs no lock any more; none may be left behind.
    assert provider._refresh_locks == {}
