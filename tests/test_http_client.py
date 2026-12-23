"""Every Fulcra API client the server builds sends through one shared httpx client."""

import threading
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
    return credentials._hosted_api(_unsigned_jwt({"fulcradynamics.com/userid": user}), time.time() + 3600)


def test_every_client_shares_one_http_client(monkeypatch, tmp_path, api_server):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    credentials.credentials_store().save(FulcraCredentials(
        access_token="stdio-token",
        access_token_expiration=datetime.now(UTC) + timedelta(hours=1),
        refresh_token="stdio-refresh",
    ))

    clients = [hosted("a"), hosted("b"), credentials._stdio_fulcra()]

    assert {id(c.http_client) for c in clients} == {id(credentials.http_client())}
    assert clients[0].oidc.http_client is credentials.http_client()  # logins and refreshes too


def test_requests_time_out_by_the_setting(monkeypatch):
    monkeypatch.setattr(settings, "http_timeout_seconds", 7.0)
    timeout = credentials.http_client().timeout
    assert (timeout.read, timeout.write, timeout.pool, timeout.connect) == (7.0, 7.0, 7.0, 7.0)

    credentials.close_http_client()
    monkeypatch.setattr(settings, "http_timeout_seconds", 45.0)
    timeout = credentials.http_client().timeout
    assert timeout.read == 45.0 and timeout.connect == 10.0  # connecting never waits longer


def test_one_users_cookies_never_reach_another(api_server):
    api_server.answer = lambda request: httpx.Response(
        200, json={}, headers={"Set-Cookie": "session=user-a; Domain=api.fulcradynamics.com; Path=/"})

    hosted("a").fulcra_api("/user/v1alpha1/info")
    hosted("b").fulcra_api("/user/v1alpha1/info")

    assert "cookie" not in api_server.requests[1].headers
    assert not credentials.http_client().cookies


def test_concurrent_requests_from_worker_threads_keep_their_own_credentials(api_server):
    """As tool calls do: many threads, one client each, all on the shared pool."""
    users = [f"user-{i}" for i in range(40)]
    seen = {}
    lock = threading.Lock()

    def answer(request):
        time.sleep(0.005)  # let requests overlap
        with lock:
            seen[request.url.params["who"]] = request.headers["Authorization"]
        return httpx.Response(200, json={})

    api_server.answer = answer
    start = threading.Barrier(len(users))

    def call(user):
        api = hosted(user)
        start.wait(timeout=10)
        api.fulcra_api("/user/v1alpha1/info", query={"who": user})

    threads = [threading.Thread(target=call, args=(user,)) for user in users]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert seen == {user: "Bearer " + _unsigned_jwt({"fulcradynamics.com/userid": user}) for user in users}


def test_closing_ends_the_client_and_a_later_request_opens_another(api_server):
    first = credentials.http_client()
    credentials.close_http_client()
    assert first.is_closed

    hosted("a").fulcra_api("/user/v1alpha1/info")
    assert credentials.http_client() is not first and len(api_server.requests) == 1


async def test_the_hosted_app_closes_the_client_at_shutdown():
    from fulcra_mcp.http_server.asgi import app

    async with app.router.lifespan_context(app):
        client = credentials.http_client()
    assert client.is_closed


# ------------------------------------------------------------------ async


async def hosted_async(user: str):
    token = _unsigned_jwt({"fulcradynamics.com/userid": user})
    return credentials._hosted_async_api(token, time.time() + 3600)


async def test_async_clients_share_one_async_http_client_and_no_login_client(api_server):
    a, b = await hosted_async("a"), await hosted_async("b")

    assert a.http_client is b.http_client is credentials.async_http_client()
    # No blocking client of its own per AsyncFulcraAPI: logins it never runs
    # would use the shared sync one; refreshes go through the async one.
    assert a.oidc.http_client is credentials.http_client()


async def test_async_client_has_the_sync_clients_settings(monkeypatch):
    monkeypatch.setattr(settings, "http_timeout_seconds", 45.0)
    client = credentials.async_http_client()
    assert client.timeout.read == 45.0 and client.timeout.connect == 10.0
    assert client.follow_redirects


async def test_async_requests_keep_their_own_credentials_and_no_cookies(api_server):
    import asyncio

    api_server.answer = lambda request: httpx.Response(
        200, json={}, headers={"Set-Cookie": "session=x; Domain=api.fulcradynamics.com; Path=/"})
    users = [f"user-{i}" for i in range(20)]
    clients = [await hosted_async(user) for user in users]

    await asyncio.gather(*(
        c.fulcra_api("/user/v1alpha1/info", query={"who": u}) for c, u in zip(clients, users)
    ))

    seen = {r.url.params["who"]: r.headers["Authorization"] for r in api_server.requests}
    assert seen == {u: "Bearer " + _unsigned_jwt({"fulcradynamics.com/userid": u}) for u in users}
    assert not any("cookie" in r.headers for r in api_server.requests)


async def test_closing_the_async_client_and_a_later_request_opens_another(api_server):
    first = credentials.async_http_client()
    await credentials.close_async_http_client()
    assert first.is_closed

    await (await hosted_async("a")).fulcra_api("/user/v1alpha1/info")
    assert credentials.async_http_client() is not first and len(api_server.requests) == 1


async def test_the_hosted_app_closes_the_async_client_at_shutdown():
    from fulcra_mcp.http_server.asgi import app

    async with app.router.lifespan_context(app):
        client = credentials.async_http_client()
    assert client.is_closed


async def test_a_file_links_client_acts_for_its_grant_on_the_shared_async_client(monkeypatch, api_server):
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
