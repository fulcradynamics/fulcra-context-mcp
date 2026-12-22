import io
import os
import time
import urllib.error
import urllib.request
from unittest.mock import create_autospec

import httpx
import pytest
from fastmcp import Client
from fulcra_api.core import FulcraAPI
from fulcra_api.exceptions import FulcraAPIError

# Settings are read at import time; force stdio mode so the suite behaves the
# same regardless of the developer's shell environment.
os.environ["FULCRA_ENVIRONMENT"] = "stdio"

from unittest.mock import patch  # noqa: E402

from fastmcp.server.auth.oidc_proxy import OIDCConfiguration  # noqa: E402
from mcp.server.auth.provider import AccessToken  # noqa: E402

import fulcra_mcp.oauth as oauth_module  # noqa: E402
from fulcra_mcp.settings import Settings  # noqa: E402

FAKE_USER_ID = "00000000-0000-0000-0000-00000000f00d"
TEST_AUTH0 = "https://auth.example"
TEST_SIGNING_KEY = "test-signing-key-" + "x" * 32


def make_test_provider(base_url: str = "http://localhost:4499", **overrides):
    """A real FulcraOIDCProxy, built without the network: Auth0 discovery is
    stubbed and state lives in memory."""
    cfg = Settings(**{
        "fulcra_environment": "hosted",
        "oidc_server_url": base_url,
        "oidc_client_id": "test-client",
        "fulcra_oidc_domain": "auth.example",
        "fulcra_api": "https://api.example/",
        "jwt_signing_key": TEST_SIGNING_KEY,
        "oauth_storage": "memory",
        **overrides,
    })
    discovery = OIDCConfiguration(
        strict=False,
        issuer=f"{TEST_AUTH0}/",
        authorization_endpoint=f"{TEST_AUTH0}/authorize",
        token_endpoint=f"{TEST_AUTH0}/oauth/token",
        jwks_uri=f"{TEST_AUTH0}/.well-known/jwks.json",
        response_types_supported=["code"],
        subject_types_supported=["public"],
        id_token_signing_alg_values_supported=["RS256"],
    )
    with patch.object(oauth_module.FulcraOIDCProxy, "get_oidc_configuration", lambda *a, **k: discovery):
        return oauth_module.build_oauth_provider(cfg)


# Bearer tokens the hosted app accepts in tests: MCP access token -> login,
# {"upstream": <Auth0 access token>, "fulcra_userid": ..., "grant": <grant id>}. Add
# entries with the `authorize` fixture (or directly, restoring them after).
AUTHORIZED: dict[str, dict] = {}


def login(bearer: str, upstream: str | None = None, fulcra_userid: str = FAKE_USER_ID, grant: str | None = None) -> dict:
    return {"upstream": upstream or f"upstream-{bearer}", "fulcra_userid": fulcra_userid, "grant": grant or f"grant-{bearer}"}


def _accept_test_logins(provider):
    """Answer the provider's token lookups from AUTHORIZED instead of a real
    Auth0 login. test_oauth.py covers the real lookups."""

    async def load_access_token(token):
        found = AUTHORIZED.get(token)
        if found is None:
            return None
        return AccessToken(
            token=found["upstream"],
            client_id="test-client",
            scopes=list(oauth_module.OIDC_SCOPES),
            expires_at=int(time.time()) + 3600,
            claims={"fulcradynamics.com/userid": found["fulcra_userid"]},
        )

    async def grant_id_for_bearer(bearer):
        found = AUTHORIZED.get(bearer)
        return found["grant"] if found else None

    async def upstream_access_token(grant_id):
        for found in AUTHORIZED.values():
            if found["grant"] == grant_id:
                return found["upstream"], time.time() + 3600
        return None

    provider.load_access_token = load_access_token
    provider.grant_id_for_bearer = grant_id_for_bearer
    provider.upstream_access_token = upstream_access_token
    return provider


# The suite runs as a stdio server, which has no OAuth provider, but it also
# drives the hosted HTTP app. Install a test provider before anything imports
# `oauth_provider` from fulcra_mcp.oauth.
oauth_module.oauth_provider = _accept_test_logins(make_test_provider())

import fulcra_mcp.tools as tools_module  # noqa: E402
from fulcra_mcp.tools import tools_mcp



@pytest.fixture
def fake_fulcra(monkeypatch):
    """Replace the FulcraAPI object with a mock so tools never hit the network.

    The mock is autospec'd against the real client class so a tool that calls a
    method the SDK no longer has (or with the wrong signature) fails here rather
    than in a user's session.
    """
    fake = create_autospec(FulcraAPI, instance=True)
    fake.get_fulcra_userid.return_value = FAKE_USER_ID
    monkeypatch.setattr(tools_module, "get_fulcra_object", lambda: fake)
    return fake


@pytest.fixture
def authorize(monkeypatch):
    """``authorize(bearer, upstream=..., fulcra_userid=..., grant=...)`` makes ``bearer``
    a valid MCP access token on the hosted app for this test; returns the
    login's grant id."""

    def _authorize(bearer: str, **kwargs) -> str:
        found = login(bearer, **kwargs)
        monkeypatch.setitem(AUTHORIZED, bearer, found)
        return found["grant"]

    return _authorize


@pytest.fixture
def app_capabilities(monkeypatch):
    """Advertise MCP Apps from every Client in the test (not a server mock)."""
    from fastmcp.apps.config import UI_EXTENSION_ID
    from mcp.client import advertise
    original = Client.__init__

    def __init__(self, *args, extensions=None, **kwargs):
        ui = advertise(UI_EXTENSION_ID, {'mimeTypes': ['text/html;profile=mcp-app']})
        original(self, *args, extensions=[*(extensions or ()), ui], **kwargs)

    monkeypatch.setattr(Client, '__init__', __init__)


@pytest.fixture
async def client():
    async with Client(tools_mcp) as c:
        yield c


@pytest.fixture
def call(client):
    """Call a tool and return its text response."""

    async def _call(name: str, args: dict | None = None) -> str:
        result = await client.call_tool(name, args or {})
        return result.content[0].text

    return _call


_REAL_URLOPEN = urllib.request.urlopen


def _urllib_bridge(request: httpx.Request) -> httpx.Response:
    """Serve an SDK request with whatever ``urllib.request.urlopen`` the test
    installed, as fulcra-api did before it moved to httpx.

    Temporary, until these tests fake the httpx transport themselves. A test
    that installed none gets an error rather than the real network."""
    urlopen = urllib.request.urlopen
    if urlopen is _REAL_URLOPEN:
        raise httpx.ConnectError(f"tests may not reach the network: {request.method} {request.url}", request=request)
    legacy = urllib.request.Request(
        str(request.url), data=request.content or None, headers=dict(request.headers), method=request.method
    )
    try:
        answer = urlopen(legacy)
    except urllib.error.HTTPError as e:
        return httpx.Response(e.code, headers=dict(e.headers or {}), content=e.read() or b"", request=request)
    except FulcraAPIError as e:  # conftest.http_error, raised from a stub
        return httpx.Response(e.status_code, headers=e.headers, content=e.body, request=request)
    status = getattr(answer, "status", None) or getattr(answer, "code", None) or 200
    headers = getattr(answer, "headers", None) or {}
    return httpx.Response(status, headers=dict(headers), content=answer.read(), request=request)


@pytest.fixture(autouse=True)
def _sdk_transport(monkeypatch):
    def default_client(self):
        return httpx.Client(transport=httpx.MockTransport(_urllib_bridge), follow_redirects=True)

    monkeypatch.setattr(FulcraAPI, "_default_http_client", default_client)

    # Uploads to storage use their own client (file_transfer.py); a test
    # that sends one fakes STORAGE_TRANSPORT or _put_chunk.
    import fulcra_mcp.file_transfer as file_transfer

    def no_storage(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"tests may not reach storage: {request.method} {request.url}", request=request)

    monkeypatch.setattr(file_transfer, "STORAGE_TRANSPORT", httpx.MockTransport(no_storage))
    monkeypatch.setattr(file_transfer, "_storage_clients", file_transfer.weakref.WeakKeyDictionary())


def http_error(code: int, body: bytes = b"", reason: str = "error") -> FulcraAPIError:
    """The error fulcra-api raises for an HTTP error status."""
    return FulcraAPIError(code, reason, body=body, url="https://api.fulcradynamics.com/data")
