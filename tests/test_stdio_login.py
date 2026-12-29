"""The local (stdio) server's sign-in.

PLAT-967: a stdio server without saved credentials keeps answering while the
device-code login waits, so get_async_fulcra_object() must never wait on the
user: the login runs as a background task.

Credentials live in the file the ``fulcra`` CLI uses, here under a temporary
XDG_CONFIG_HOME; refreshes go through fulcra-api's CredentialsFile, and
Auth0's token endpoint is answered on the test transport.
"""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from fastmcp.exceptions import ToolError
from fulcra_api.credentials import FulcraCredentials

from fulcra_mcp import credentials
from fulcra_mcp.settings import settings

# Far below any wait the implementation could reasonably want; the old code
# waited up to 30 seconds here.
FAST = 1.0


def fresh_creds() -> FulcraCredentials:
    return FulcraCredentials(
        access_token="fake-token",
        access_token_expiration=datetime.now(UTC) + timedelta(hours=1),
        refresh_token="fake-refresh",
    )


def expired_creds() -> FulcraCredentials:
    return FulcraCredentials(
        access_token="old",
        access_token_expiration=datetime.now(UTC) - timedelta(minutes=1),
        refresh_token="r1",
    )


@pytest.fixture
def store(tmp_path, monkeypatch):
    """The credentials file, empty, under a temporary config directory."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(settings, "fulcra_environment", "stdio")
    return credentials.credentials_store()


@pytest.fixture
def login(store, monkeypatch):
    """Stdio mode with no saved credentials and a scripted device flow.

    Set ``login.flow`` to an async function taking the prompt callback and
    returning credentials (or raising). ``login.started`` counts logins begun.
    """

    class Login:
        flow = None
        started = 0

    state = Login()

    async def device_flow(prompt):
        state.started += 1
        return await state.flow(prompt)

    monkeypatch.setattr(credentials, "_login_task", None)
    monkeypatch.setattr(credentials, "_login_prompt", None)
    monkeypatch.setattr(credentials, "_login_error", None)
    monkeypatch.setattr(credentials, "_device_flow", device_flow)
    monkeypatch.setattr(credentials.webbrowser, "open_new_tab", lambda uri: True)
    yield state
    task = credentials._login_task
    if task is not None:
        task.cancel()


@pytest.fixture
def auth0(monkeypatch):
    """Answer refreshes at Auth0's token endpoint with ``auth0.answer(form)``;
    ``auth0.spent`` lists the refresh tokens sent."""

    class Auth0:
        spent: list[str]

        @staticmethod
        async def answer(form):
            return httpx.Response(200, json={
                "access_token": "new", "expires_in": 3600, "refresh_token": "r2"})

    async def handle(request):
        assert request.url.path == "/oauth/token"
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        Auth0.spent.append(form["refresh_token"])
        return await Auth0.answer(form)

    monkeypatch.setattr(credentials, "HTTP_TRANSPORT", httpx.MockTransport(handle))
    Auth0.spent = []
    return Auth0


async def call() -> str:
    """Call get_async_fulcra_object(), which must raise; return the message
    and check that it came back promptly."""
    began = time.monotonic()
    with pytest.raises(ToolError) as err:
        await credentials.get_async_fulcra_object()
    assert time.monotonic() - began < FAST
    return str(err.value)


async def login_done():
    task = credentials._login_task
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), 5)


async def test_a_tool_call_returns_while_the_device_code_is_fetched(login):
    release = asyncio.Event()

    async def flow(prompt):
        await release.wait()  # the device-code request is stalled
        return fresh_creds()

    login.flow = flow

    assert "starting" in await call()
    assert "starting" in await call()  # the same login, still starting
    assert login.started == 1
    release.set()
    await login_done()


async def test_pending_login_reports_url_and_code_and_is_reused(login):
    release = asyncio.Event()

    async def flow(prompt):
        prompt("device-code", "https://auth.example/activate", "ABCD-EFGH")
        await release.wait()
        return fresh_creds()

    login.flow = flow
    await call()  # starts the login; it has no code yet
    await asyncio.sleep(0)  # the login task runs up to waiting for the user

    message = await call()
    assert "https://auth.example/activate" in message
    assert "ABCD-EFGH" in message
    assert login.started == 1
    release.set()
    await login_done()


async def test_completed_login_is_saved_and_used(login, store):
    async def flow(prompt):
        return fresh_creds()

    login.flow = flow

    await call()
    await login_done()

    assert store.load().access_token == "fake-token"
    api = await credentials.get_async_fulcra_object()
    assert api.fulcra_credentials.access_token == "fake-token"
    assert login.started == 1


async def test_failed_login_is_reported_once_then_a_new_one_starts(login):
    async def flow(prompt):
        raise RuntimeError("expired_token: the device code has expired")

    login.flow = flow

    await call()
    await login_done()

    message = await call()
    assert "expired" in message and "starting" not in message
    assert login.started == 1

    # The failure was reported once; the next call begins a new login.
    await call()
    await login_done()
    assert login.started == 2


async def test_an_expiring_token_is_refreshed_and_saved_for_the_cli(store, auth0):
    store.save(expired_creds())

    api = await credentials.get_async_fulcra_object()

    assert api.fulcra_credentials.access_token == "new"
    saved = store.load()
    assert (saved.access_token, saved.refresh_token) == ("new", "r2")
    assert auth0.spent == ["r1"]


async def test_a_rejected_refresh_token_starts_a_new_login(login, store, auth0):
    store.save(expired_creds())

    async def rejected(form):
        return httpx.Response(403, content=json.dumps(
            {"error": "invalid_grant", "error_description": "Unknown or invalid refresh token."}))

    auth0.answer = rejected
    release = asyncio.Event()

    async def flow(prompt):
        await release.wait()
        return fresh_creds()

    login.flow = flow

    assert "starting" in await call()
    await asyncio.sleep(0)
    assert login.started == 1
    release.set()
    await login_done()


async def test_concurrent_tool_calls_spend_the_refresh_token_once(store, auth0):
    """With refresh-token rotation, spending the same refresh token twice
    makes Auth0 revoke the session. The credentials file's lock lets one call
    refresh while the others wait and then reuse what it saved."""
    store.save(expired_creds())

    async def slow(form):
        await asyncio.sleep(0.05)  # long enough for the other calls to arrive
        return httpx.Response(200, json={"access_token": "new", "expires_in": 3600, "refresh_token": "r2"})

    auth0.answer = slow

    apis = await asyncio.gather(*(credentials.get_async_fulcra_object() for _ in range(4)))

    assert auth0.spent == ["r1"]
    assert [api.fulcra_credentials.access_token for api in apis] == ["new"] * 4


async def test_the_device_login_runs_on_the_async_client_and_prints_nothing_to_stdout(
    store, monkeypatch, capsys
):
    """The real login, against a fake Auth0: the code, one pending poll, then
    the token. stdout carries the JSON-RPC stream, so the prompt goes to stderr."""
    polls = []

    def handle(request):
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if request.url.path == "/oauth/device/code":
            return httpx.Response(200, json={
                "device_code": "dev", "user_code": "ABCD-EFGH", "expires_in": 60, "interval": 0,
                "verification_uri_complete": "https://auth.example/activate?user_code=ABCD-EFGH"})
        assert request.url.path == "/oauth/token" and form["device_code"] == "dev"
        polls.append(form)
        if len(polls) == 1:
            return httpx.Response(403, json={"error": "authorization_pending"})
        return httpx.Response(200, json={"access_token": "signed-in", "expires_in": 3600, "refresh_token": "r"})

    monkeypatch.setattr(credentials, "HTTP_TRANSPORT", httpx.MockTransport(handle))
    opened = []
    monkeypatch.setattr(credentials.webbrowser, "open_new_tab", opened.append)
    monkeypatch.setattr(credentials, "_login_task", None)
    monkeypatch.setattr(credentials, "_login_prompt", None)
    monkeypatch.setattr(credentials, "_login_error", None)

    await call()
    await login_done()

    assert len(polls) == 2
    assert store.load().access_token == "signed-in"
    async with asyncio.timeout(5):  # the browser opens in a worker thread
        while not opened:
            await asyncio.sleep(0.01)
    assert opened == ["https://auth.example/activate?user_code=ABCD-EFGH"]
    out, err = capsys.readouterr()
    assert "ABCD-EFGH" not in out and "ABCD-EFGH" in err
