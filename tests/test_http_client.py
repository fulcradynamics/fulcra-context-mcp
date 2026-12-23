"""Every Fulcra API client the server builds sends through one shared httpx client."""

import asyncio
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fulcra_api.credentials import FulcraCredentials

from conftest import _unsigned_jwt
from fulcra_mcp import credentials
from fulcra_mcp.settings import settings


@pytest.fixture
def api_server(monkeypatch):
    """Answer the shared client's requests; ``api_server.requests`` records them."""

    class Server:
        requests: list[httpx.Request] = []

        @staticmethod
        def answer(request):
            return httpx.Response(200, json={})

    def handle(request):
        Server.requests.append(request)
        return Server.answer(request)

    monkeypatch.setattr(credentials, "HTTP_TRANSPORT", httpx.MockTransport(handle))
    Server.requests = []
    return Server


def hosted(user: str):
    token = _unsigned_jwt({"fulcradynamics.com/userid": user})
    return credentials._hosted_async_api(token, time.time() + 3600)


async def test_every_client_shares_one_http_client(monkeypatch, tmp_path, api_server):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    credentials.credentials_store().save(FulcraCredentials(
        access_token="stdio-token",
        access_token_expiration=datetime.now(UTC) + timedelta(hours=1),
        refresh_token="stdio-refresh",
    ))

    clients = [hosted("a"), hosted("b"), await credentials._stdio_fulcra()]

    assert {id(c.http_client) for c in clients} == {id(credentials.async_http_client())}


async def test_no_client_opens_a_blocking_client_of_its_own(api_server):
    """AsyncFulcraAPI would give its ``oidc`` a blocking client, for login
    methods the server never calls on it, and never close it. Here that one
    sends nothing; logins and refreshes go through the async client."""
    a, b = hosted("a"), hosted("b")

    assert a.oidc.http_client is b.oidc.http_client is credentials._NO_BLOCKING_CLIENT
    with pytest.raises(RuntimeError, match="aren't used here"):
        a.oidc.http_client.get("https://auth.example/")
    assert not api_server.requests


async def test_requests_time_out_by_the_setting(monkeypatch):
    monkeypatch.setattr(settings, "http_timeout_seconds", 7.0)
    timeout = credentials.async_http_client().timeout
    assert (timeout.read, timeout.write, timeout.pool, timeout.connect) == (7.0, 7.0, 7.0, 7.0)

    await credentials.close_async_http_client()
    monkeypatch.setattr(settings, "http_timeout_seconds", 45.0)
    client = credentials.async_http_client()
    assert client.timeout.read == 45.0 and client.timeout.connect == 10.0  # connecting never waits longer
    assert client.follow_redirects


async def test_concurrent_requests_keep_their_own_credentials_and_no_cookies(api_server):
    async def answer(request):
        await asyncio.sleep(0.005)  # let requests overlap
        return httpx.Response(
            200, json={}, headers={"Set-Cookie": "session=x; Domain=api.fulcradynamics.com; Path=/"})

    api_server.answer = answer
    users = [f"user-{i}" for i in range(40)]
    clients = [hosted(user) for user in users]

    await asyncio.gather(*(
        c.fulcra_api("/user/v1alpha1/info", query={"who": u}) for c, u in zip(clients, users)
    ))

    seen = {r.url.params["who"]: r.headers["Authorization"] for r in api_server.requests}
    assert seen == {u: "Bearer " + _unsigned_jwt({"fulcradynamics.com/userid": u}) for u in users}
    assert not any("cookie" in r.headers for r in api_server.requests)
    assert not credentials.async_http_client().cookies


async def test_closing_ends_the_client_and_a_later_request_opens_another(api_server):
    first = credentials.async_http_client()
    await credentials.close_async_http_client()
    assert first.is_closed

    await hosted("a").fulcra_api("/user/v1alpha1/info")
    assert credentials.async_http_client() is not first and len(api_server.requests) == 1


async def test_the_hosted_app_closes_the_client_at_shutdown():
    from fulcra_mcp.http_server.asgi import app

    async with app.router.lifespan_context(app):
        client = credentials.async_http_client()
    assert client.is_closed


async def test_a_file_links_client_acts_for_its_grant_on_the_shared_client(monkeypatch, api_server):
    token = _unsigned_jwt({"fulcradynamics.com/userid": "link-owner"})

    class Provider:
        async def upstream_access_token(self, grant_id):
            return (token, time.time() + 3600) if grant_id == "live" else None

    monkeypatch.setattr(credentials, "oauth_provider", Provider())

    assert await credentials.fulcra_for_grant("ended") is None
    fulcra = await credentials.fulcra_for_grant("live")
    assert fulcra.http_client is credentials.async_http_client()
    await fulcra.fulcra_api("/user/v1alpha1/info")
    assert api_server.requests[-1].headers["Authorization"] == "Bearer " + token
