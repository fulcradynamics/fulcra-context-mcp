"""The hosted server's OAuth: FastMCP's OIDCProxy in front of Fulcra's Auth0.

The app under test (fulcra_mcp.http_server.asgi) has a real FulcraOIDCProxy whose Auth0
discovery is stubbed (conftest.make_test_provider). Token *validation* there is
faked, since it would need a real Auth0 token; the tests below that build their
own provider use the proxy's real stores instead.
"""

import json
import re
import time
import urllib.parse
from unittest.mock import AsyncMock

import httpx
import pytest
from fastmcp.server.auth.oauth_proxy.models import JTIMapping, UpstreamTokenSet
from mcp.server.auth.provider import AuthorizationParams, AuthorizeError
from mcp.shared.auth import OAuthClientInformationFull
from starlette.applications import Starlette

from conftest import make_test_provider
from fulcra_mcp import file_transfer, oauth
from fulcra_mcp.http_server.asgi import app
from fulcra_mcp.settings import Settings, settings

ORIGIN = "http://localhost:4499"  # the test provider's OIDC_SERVER_URL
MOUNTS = ["", "/mcp", "/MCP", "/openai/mcp", "/claude/mcp", "/hermes/mcp"]


def http_client(**kwargs) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN, **kwargs)


# --- discovery ----------------------------------------------------------------


@pytest.mark.parametrize("mount", MOUNTS)
async def test_authorization_server_metadata_names_the_server_origin(mount):
    async with http_client() as client:
        response = await client.get(f"{mount}/.well-known/oauth-authorization-server")

    assert response.status_code == 200
    doc = response.json()
    assert doc["issuer"] == f"{ORIGIN}/"
    assert doc["authorization_endpoint"] == f"{ORIGIN}/authorize"
    assert doc["token_endpoint"] == f"{ORIGIN}/token"
    assert doc["registration_endpoint"] == f"{ORIGIN}/register"


@pytest.mark.parametrize(
    "path, resource",
    [
        ("/.well-known/oauth-protected-resource", f"{ORIGIN}/"),
        ("/.well-known/oauth-protected-resource/mcp", f"{ORIGIN}/mcp"),
        ("/.well-known/oauth-protected-resource/openai/mcp", f"{ORIGIN}/openai/mcp"),
        ("/.well-known/oauth-protected-resource/claude/mcp", f"{ORIGIN}/claude/mcp"),
        ("/.well-known/oauth-protected-resource/hermes/mcp", f"{ORIGIN}/hermes/mcp"),
    ],
)
async def test_protected_resource_metadata_names_each_endpoint(path, resource):
    async with http_client() as client:
        doc = (await client.get(path)).json()

    assert doc["resource"] == resource
    assert doc["authorization_servers"] == [f"{ORIGIN}/"]


@pytest.mark.parametrize("path", [
    "/", "/mcp", "/mcp/", "/MCP", "/MCP/",
    "/openai/mcp", "/openai/mcp/", "/claude/mcp", "/claude/mcp/",
    "/hermes/mcp", "/hermes/mcp/",
])
async def test_401_metadata_identifies_requested_endpoint(path):
    async with http_client() as client:
        response = await client.post(path, json={})
        assert response.status_code == 401
        challenge = response.headers["www-authenticate"]
        metadata_url = re.search(r'resource_metadata="([^"]+)"', challenge)
        assert metadata_url, challenge
        metadata = await client.get(metadata_url.group(1))

    assert metadata.status_code == 200
    assert metadata.json()["resource"] == str(response.request.url)


# --- login --------------------------------------------------------------------


def proxy_browser(proxy) -> httpx.AsyncClient:
    routes = proxy.get_routes(mcp_path="/")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=routes)), base_url=ORIGIN)


@pytest.fixture
async def login_proxy(monkeypatch):
    """A hosted provider with a native client and a stale deployment setting."""
    monkeypatch.setenv("OAUTH_CONSENT", "never")
    proxy = make_test_provider(ORIGIN)
    proxy.set_mcp_path("/")
    client = OAuthClientInformationFull(
        client_id="client-1",
        redirect_uris=["http://127.0.0.1:8765/cb"],
        token_endpoint_auth_method="none",
    )
    await proxy.register_client(client)
    return proxy, await proxy.get_client("client-1")


def authorize_params(resource: str | None = None) -> AuthorizationParams:
    return AuthorizationParams(
        state="client-state",
        scopes=["openid", "profile"],
        code_challenge="x" * 43,
        redirect_uri="http://127.0.0.1:8765/cb",
        redirect_uri_provided_explicitly=True,
        resource=resource,
    )


async def submit_consent(browser: httpx.AsyncClient, url: str, action: str, redirect_uri: str) -> str:
    """Use the rendered form and the cookies issued to this browser."""
    assert url.startswith(f"{ORIGIN}/consent?")
    page = await browser.get(url)
    assert page.status_code == 200
    assert redirect_uri in page.text
    fields = dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]+)"', page.text))
    response = await browser.post(url, data={**fields, "action": action})
    assert response.is_redirect
    return response.headers["location"]


async def test_approved_login_goes_to_auth0_for_a_refreshable_fulcra_api_token(login_proxy):
    proxy, client = login_proxy

    params = authorize_params()
    consent = await proxy.authorize(client, params)
    async with proxy_browser(proxy) as browser:
        url = await submit_consent(browser, consent, "approve", str(params.redirect_uri))

    assert url.startswith("https://auth.example/authorize?")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    # Unchanged from the earlier provider, so Auth0's allowed callbacks match.
    assert query["redirect_uri"] == [f"{ORIGIN}/callback"]
    assert query["client_id"] == ["test-client"]
    assert query["audience"] == ["https://api.example/"]
    assert query["screen_hint"] == ["signup"]
    assert set(query["scope"][0].split()) >= {"openid", "profile", "email", "offline_access"}
    assert query["code_challenge_method"] == ["S256"]
    # Auth0 would take a resource as the API to issue for, over the audience.
    assert "resource" not in query


@pytest.mark.parametrize("mount", MOUNTS)
async def test_new_client_can_be_denied_on_every_endpoint(mount):
    redirect_uri = "https://client.example/cb"
    async with http_client() as browser:
        registration = await browser.post("/register", json={
            "client_name": "Example app",
            "application_type": "web",
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
        })
        assert registration.status_code == 201
        response = await browser.get(f"{mount}/authorize", params={
            "client_id": registration.json()["client_id"],
            "response_type": "code",
            "scope": "openid",
            "state": "client-state",
            "redirect_uri": redirect_uri,
            "resource": f"{ORIGIN}{mount or '/'}",
            "code_challenge": "x" * 43,
            "code_challenge_method": "S256",
        })
        assert response.is_redirect
        denied = await submit_consent(browser, response.headers["location"], "deny", redirect_uri)

    assert denied.startswith(f"{redirect_uri}?")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(denied).query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == ["client-state"]
    assert "code" not in query and "access_token" not in query


async def test_only_the_approving_browser_can_finish_login(login_proxy, monkeypatch):
    proxy, client = login_proxy
    upstream = AsyncMock()
    upstream.fetch_token.return_value = {"access_token": "auth0-access", "expires_in": 3600}
    monkeypatch.setattr(proxy, "_create_upstream_oauth_client", lambda: upstream)
    params = authorize_params()
    async with proxy_browser(proxy) as browser, proxy_browser(proxy) as other:
        consent = await proxy.authorize(client, params)
        url = await submit_consent(browser, consent, "approve", str(params.redirect_uri))
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
        callback = {"state": state, "code": "auth0-code"}
        refused = await other.get("/callback", params=callback)
        assert refused.status_code == 403
        upstream.fetch_token.assert_not_awaited()

        accepted = await browser.get("/callback", params=callback)
        assert accepted.is_redirect
        location = accepted.headers["location"]
        assert location.startswith(f"{params.redirect_uri}?")
        assert "code" in urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        upstream.fetch_token.assert_awaited_once()


async def test_repeat_login_in_the_same_browser_requires_fresh_consent(login_proxy):
    proxy, client = login_proxy
    params = authorize_params()
    async with proxy_browser(proxy) as browser:
        consent = await proxy.authorize(client, params)
        await submit_consent(browser, consent, "approve", str(params.redirect_uri))

        # A direct navigation in the same browser would be silent in remember mode.
        again = await proxy.authorize(client, params)
        page = await browser.get(again, headers={"Sec-Fetch-Site": "none"})
        assert page.status_code == 200
        assert str(params.redirect_uri) in page.text


async def test_a_resource_on_another_server_is_refused(login_proxy):
    proxy, client = login_proxy

    with pytest.raises(AuthorizeError):
        await proxy.authorize(client, authorize_params(resource="https://elsewhere.example/mcp"))


async def test_the_callback_route_is_served():
    async with http_client() as client:
        response = await client.get("/callback", params={"code": "c", "state": "unknown"})
    # Handled by the proxy (an unknown login), not a 404 or the MCP endpoint.
    assert response.status_code == 400


# --- acting for a login later (file links) -----------------------------------


@pytest.fixture
def grants():
    """A provider holding one login: a JTI mapping and its Auth0 tokens."""
    proxy = make_test_provider(ORIGIN)
    proxy.set_mcp_path("/")

    async def add(expires_in: float, refresh_token: str | None = "auth0-refresh"):
        now = time.time()
        tokens = UpstreamTokenSet(
            upstream_token_id="grant-1",
            access_token="auth0-access",
            refresh_token=refresh_token,
            refresh_token_expires_at=None,
            expires_at=now + expires_in,
            token_type="Bearer",
            scope="openid profile",
            client_id="client-1",
            created_at=now,
        )
        await proxy._upstream_token_store.put(key="grant-1", value=tokens)
        await proxy._jti_mapping_store.put(
            key="jti-1", value=JTIMapping(jti="jti-1", upstream_token_id="grant-1", created_at=now)
        )
        return proxy.jwt_issuer.issue_access_token(client_id="client-1", scopes=["openid"], jti="jti-1")

    return proxy, add


async def test_an_mcp_token_names_its_login(grants):
    proxy, add = grants
    bearer = await add(expires_in=3600)

    assert await proxy.grant_id_for_bearer(bearer) == "grant-1"
    assert await proxy.grant_id_for_bearer("not-a-jwt") is None
    other = make_test_provider(ORIGIN, jwt_signing_key="another-key-" + "y" * 32)
    other.set_mcp_path("/")
    assert await other.grant_id_for_bearer(bearer) is None


async def test_a_fresh_auth0_token_is_used_as_is(grants, monkeypatch):
    proxy, add = grants
    await add(expires_in=3600)

    async def no_refresh(tokens):
        raise AssertionError("refreshed a fresh token")

    monkeypatch.setattr(proxy, "_try_transparent_refresh", no_refresh)

    token, expires_at = await proxy.upstream_access_token("grant-1")
    assert token == "auth0-access" and expires_at > time.time() + 3000
    assert await proxy.upstream_access_token("unknown-grant") is None


async def test_an_expiring_auth0_token_is_refreshed_first(grants, monkeypatch):
    proxy, add = grants
    await add(expires_in=30)

    async def refresh(tokens):
        tokens.access_token = "auth0-refreshed"
        tokens.expires_at = time.time() + 3600
        await proxy._upstream_token_store.put(key=tokens.upstream_token_id, value=tokens)
        return tokens

    monkeypatch.setattr(proxy, "_try_transparent_refresh", refresh)

    token, _ = await proxy.upstream_access_token("grant-1")
    assert token == "auth0-refreshed"


async def test_a_login_that_cannot_be_renewed_has_ended(grants, monkeypatch):
    proxy, add = grants
    await add(expires_in=-10)

    async def refused(tokens):
        raise RuntimeError("refresh token revoked")

    monkeypatch.setattr(proxy, "_try_transparent_refresh", refused)

    assert await proxy.upstream_access_token("grant-1") is None


@pytest.mark.parametrize(
    "tool, arguments, link",
    [
        ("write_file", {"path": "/reports/q3.xlsx", "encoding": "upload_link"}, "/files/upload/"),
        ("read_file", {"path": "/reports/q3.xlsx", "as_link": True}, "/files/download/"),
    ],
)
async def test_file_links_are_made_for_the_caller_s_login(
    monkeypatch, tmp_path, fake_fulcra, authorize, tool, arguments, link
):
    """Through the real endpoint: tools run in worker threads, and must still
    find the request's login."""
    fake_fulcra.resolve_filepath.return_value = [
        {"id": "file-1", "name": "q3.xlsx", "path": "/reports/q3.xlsx", "size": 3}
    ]
    monkeypatch.setattr(settings, "fulcra_environment", "hosted")
    monkeypatch.setattr(settings, "oidc_server_url", "https://mcp.example/")
    monkeypatch.setattr(settings, "state_path", tmp_path)
    grant = authorize("mcp_test")
    headers = {
        "Authorization": "Bearer mcp_test",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}}
    async with app.router.lifespan_context(app), http_client(headers=headers) as client:
        response = await client.post("/mcp", json=call)

    assert response.status_code == 200
    token = re.search(rf"https://mcp\.example{link}([A-Za-z0-9_-]+)", response.text).group(1)
    kind = "upload_links" if "upload" in link else "download_links"
    assert file_transfer._load_record(kind, token)["grant_id"] == grant


async def test_a_chunk_upload_finds_the_caller_s_login_on_the_event_loop(
    monkeypatch, tmp_path, fake_fulcra, authorize
):
    """upload_file_chunk is async, so it looks the login up with an await
    rather than from a worker thread, and the upload stays the caller's."""
    import base64

    stored = []
    monkeypatch.setattr(settings, "fulcra_environment", "hosted")
    monkeypatch.setattr(settings, "state_path", tmp_path)
    monkeypatch.setattr(file_transfer, "STORAGE_TRANSPORT", httpx.MockTransport(
        lambda request: stored.append(request.content) or httpx.Response(200)))
    fake_fulcra.fulcra_api.return_value = b'{"url": "https://storage.example/u", "file": {}}'
    authorize("mcp_owner")
    authorize("mcp_other", grant="another-login")

    def call(name, arguments):
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}

    def headers(bearer):
        return {"Authorization": f"Bearer {bearer}", "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json"}

    async with app.router.lifespan_context(app), http_client() as client:
        started = await client.post("/mcp", json=call("start_file_upload", {"path": "/a.txt", "size": 3}),
                                    headers=headers("mcp_owner"))
        upload_id = re.search(r'\\?"upload_id\\?": ?\\?"([A-Za-z0-9_-]+)', started.text).group(1)
        chunk = {"upload_id": upload_id, "offset": 0, "data": base64.b64encode(b"abc").decode()}
        other = await client.post("/mcp", json=call("upload_file_chunk", chunk), headers=headers("mcp_other"))
        mine = await client.post("/mcp", json=call("upload_file_chunk", chunk), headers=headers("mcp_owner"))

    assert "No upload" in other.text and stored == [b"abc"]
    assert mine.status_code == 200 and '"done":true' in mine.text.replace(" ", "")


def test_without_a_configured_origin_links_point_at_localhost(monkeypatch):
    monkeypatch.setattr(settings, "oidc_server_url", None)
    assert settings.public_origin == f"http://localhost:{settings.port}"


# --- state storage --------------------------------------------------------------


def hosted_settings(tmp_path, **overrides) -> Settings:
    values = dict(
        fulcra_environment="hosted",
        oidc_server_url=ORIGIN,
        oidc_client_id="test-client",
        fulcra_oidc_domain="auth.example",
        fulcra_api="https://api.example/",
        jwt_signing_key="k" * 48,
        state_path=tmp_path,
        valkey_host=None,
        oauth_storage=None,
    )
    return Settings(**(values | overrides))


async def test_oauth_state_is_encrypted_on_disk_and_survives_a_restart(tmp_path):
    cfg = hosted_settings(tmp_path)
    assert oauth.storage_backend(cfg) == "file"

    await oauth.build_client_storage(cfg).put(
        key="k", value={"refresh_token": "auth0-secret"}, collection="mcp-upstream-tokens"
    )

    on_disk = b"".join(p.read_bytes() for p in (tmp_path / "oauth").rglob("*") if p.is_file())
    assert on_disk and b"auth0-secret" not in on_disk
    # A new process with the same key reads it back.
    again = oauth.build_client_storage(hosted_settings(tmp_path))
    assert await again.get(key="k", collection="mcp-upstream-tokens") == {"refresh_token": "auth0-secret"}
    # Under another key it reads as missing: the client signs in again.
    other = oauth.build_client_storage(hosted_settings(tmp_path, jwt_signing_key="j" * 48))
    assert await other.get(key="k", collection="mcp-upstream-tokens") is None


def test_valkey_is_used_when_configured(tmp_path):
    from key_value.aio.stores.valkey import ValkeyStore

    cfg = hosted_settings(tmp_path, valkey_host="valkey.internal")
    assert oauth.storage_backend(cfg) == "valkey"
    # Connects lazily: building it needs no server.
    assert isinstance(oauth._raw_store(cfg), ValkeyStore)
    assert oauth.storage_backend(hosted_settings(tmp_path, valkey_host="v", oauth_storage="file")) == "file"


def test_a_hosted_server_refuses_to_start_without_its_settings(tmp_path):
    with pytest.raises(RuntimeError, match="OIDC_SERVER_URL.*JWT_SIGNING_KEY|JWT_SIGNING_KEY.*OIDC_SERVER_URL"):
        oauth.build_oauth_provider(hosted_settings(tmp_path, oidc_server_url=None, jwt_signing_key=None))


def test_a_stdio_server_has_no_oauth_provider(tmp_path):
    assert oauth.build_oauth_provider(hosted_settings(tmp_path, fulcra_environment="stdio")) is None


# --- client registrations: plain files in state_path, as the old provider kept them


LEGACY_CLIENT_ID = "25acda85-c191-4289-aceb-f9e1c0c455d0"
LEGACY_REDIRECT = "https://chatgpt.com/connector/oauth/abc123"


def legacy_client_record() -> dict:
    """A registration exactly as the previous provider wrote it (prod shape,
    secret replaced)."""
    return {
        "redirect_uris": [LEGACY_REDIRECT],
        "token_endpoint_auth_method": "client_secret_post",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "openid profile name email",
        "client_name": "ChatGPT",
        "client_uri": None, "logo_uri": None, "contacts": None, "tos_uri": None,
        "policy_uri": None, "jwks_uri": None, "jwks": None, "software_id": None,
        "software_version": None,
        "client_id": LEGACY_CLIENT_ID,
        "client_secret": "legacy-secret",
        "client_id_issued_at": 1793129469,
        "client_secret_expires_at": None,
        "issuer": None,
    }


@pytest.fixture
def file_proxy(tmp_path):
    """A provider keeping state on disk under tmp_path, with one client
    registered by the previous provider."""
    (tmp_path / f"{LEGACY_CLIENT_ID}.json").write_text(json.dumps(legacy_client_record()))
    proxy = make_test_provider(ORIGIN, oauth_storage="file", state_path=tmp_path)
    proxy.set_mcp_path("/")
    return proxy


async def test_a_client_registered_by_the_old_provider_is_found(file_proxy):
    client = await file_proxy.get_client(LEGACY_CLIENT_ID)

    assert client is not None
    assert client.client_name == "ChatGPT"
    assert [str(u) for u in client.redirect_uris] == [LEGACY_REDIRECT]
    assert client.scope == "openid profile name email"
    assert client.token_endpoint_auth_method == "client_secret_post"


async def test_a_client_registered_by_the_old_provider_can_sign_in(file_proxy):
    client = await file_proxy.get_client(LEGACY_CLIENT_ID)
    params = authorize_params().model_copy(update={"redirect_uri": LEGACY_REDIRECT})

    consent = await file_proxy.authorize(client, params)
    async with proxy_browser(file_proxy) as browser:
        url = await submit_consent(browser, consent, "approve", LEGACY_REDIRECT)

    assert url.startswith("https://auth.example/authorize?")


@pytest.mark.parametrize(("secret", "error"), [
    ("legacy-secret", "invalid_grant"),  # client accepted; only the made-up code is refused
    ("wrong-secret", "invalid_client"),
])
async def test_a_client_registered_by_the_old_provider_authenticates_with_its_secret(file_proxy, secret, error):
    async with proxy_browser(file_proxy) as client:
        response = await client.post("/token", data={
            "grant_type": "authorization_code",
            "code": "no-such-code",
            "redirect_uri": LEGACY_REDIRECT,
            "code_verifier": "x" * 43,
            "client_id": LEGACY_CLIENT_ID,
            "client_secret": secret,
        })

    assert response.json()["error"] == error


async def test_a_new_registration_is_a_plain_file_the_old_provider_could_read(file_proxy, tmp_path):
    await file_proxy.register_client(OAuthClientInformationFull(
        client_id="new-client",
        redirect_uris=["https://client.example/cb"],
        client_name="New",
    ))

    raw = (tmp_path / "new-client.json").read_text()
    record = OAuthClientInformationFull.model_validate_json(raw)
    assert record.client_name == "New"
    assert [str(u) for u in record.redirect_uris] == ["https://client.example/cb"]
    # Only the standard client record: nothing of FastMCP's own.
    assert set(json.loads(raw)) <= set(OAuthClientInformationFull.model_fields)
    # Not in the encrypted store as well.
    assert not any(b"new-client" in p.read_bytes() for p in (tmp_path / "oauth").rglob("*") if p.is_file())
    # And the proxy finds it again.
    assert (await file_proxy.get_client("new-client")).client_name == "New"


async def test_other_oauth_state_stays_encrypted_beside_client_files(tmp_path):
    storage = oauth.build_client_storage(hosted_settings(tmp_path))

    await storage.put(key="k", value={"refresh_token": "auth0-secret"}, collection="mcp-upstream-tokens")

    assert not (tmp_path / "k.json").exists()
    on_disk = b"".join(p.read_bytes() for p in (tmp_path / "oauth").rglob("*") if p.is_file())
    assert on_disk and b"auth0-secret" not in on_disk


@pytest.mark.parametrize("client_id", ["../escape", ".hidden", "a/b", "https://example.com/client.json", ""])
async def test_a_client_id_that_is_not_a_plain_file_name_is_never_a_path(file_proxy, tmp_path, client_id):
    (tmp_path.parent / "escape.json").write_text(json.dumps(legacy_client_record()))

    assert await file_proxy._client_store.get(key=client_id) is None
    with pytest.raises(ValueError):
        await file_proxy.register_client(OAuthClientInformationFull(
            client_id=client_id, redirect_uris=["https://client.example/cb"],
        ))
