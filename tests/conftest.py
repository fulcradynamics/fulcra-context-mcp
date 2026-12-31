import functools
import inspect
import os
import sys
import time
import typing
import unittest.mock
from unittest.mock import create_autospec

import httpx
import pytest
from fastmcp import Client
from fulcra_api.client import AsyncFulcraAPI
from fulcra_api.client._namespace import Namespace, operation
from fulcra_api.client._user import User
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


def _operation_stub(name: str, op: operation):
    """A callable with the signature an SDK operation has once bound, on
    ``AsyncFulcraAPI``: awaiting it gives its ``return_value`` (or what a
    plain ``side_effect`` function returns; an ``async def`` one is awaited)."""
    signature = inspect.signature(op.steps)

    async def stub(*args, **kwargs): ...

    stub.__name__ = name
    stub.__signature__ = signature.replace(
        parameters=list(signature.parameters.values())[1:],
        return_annotation=inspect.Signature.empty,
    )
    mocked = create_autospec(stub)
    # Unset, it gives a plain MagicMock (an AsyncMock's would give another
    # AsyncMock, whose methods return coroutines).
    mocked.return_value = unittest.mock.MagicMock()
    return mocked


def _sdk_namespaces(cls) -> dict[str, type]:
    """The client's namespaces (``records``, ``data_types``...) and their classes."""
    found = {}
    for name in dir(cls):
        attr = inspect.getattr_static(cls, name, None)
        if isinstance(attr, property):
            hints = typing.get_type_hints(attr.fget, vars(sys.modules[attr.fget.__module__]))
            returned = typing.get_origin(hints.get("return")) or hints.get("return")
            if isinstance(returned, type) and issubclass(returned, Namespace):
                found[name] = returned
    return found


def sdk_fake(cls=AsyncFulcraAPI):
    """``create_autospec(cls, instance=True)``, with what autospec gets wrong
    about fulcra-api fixed: its ``operation`` methods (``calendar_events``,
    ``records.get``...) are callable with their real signatures, and each
    namespace (``fake.data_types``) is itself an autospec'd fake."""
    called = inspect.getattr_static(cls, "__call__", None)
    if isinstance(called, operation):
        # A callable namespace (``client.tags()``): autospec needs a plain
        # __call__ to read the signature from.
        cls = type(cls.__name__, (cls,), {"__call__": called.steps})
    fake = create_autospec(cls, instance=True)
    for name in dir(cls):
        attr = inspect.getattr_static(cls, name, None)
        if isinstance(attr, operation):
            fake.attach_mock(_operation_stub(name, attr), name)
    for name, namespace in _sdk_namespaces(cls).items():
        # attached, so its calls show in fake.mock_calls (as "records.get"...)
        fake.attach_mock(sdk_fake(namespace), name)
    if cls is User:
        # Any made-up user is taken as an ID, as real IDs are; handles are
        # tested against the real SDK, in test_handles.py.
        fake.resolve_ids.side_effect = list
    return fake


@pytest.fixture
def fake_fulcra(monkeypatch):
    """Replace the Fulcra API client with a mock so tools never hit the network.

    The mock is autospec'd against ``AsyncFulcraAPI`` so a tool that calls a
    method the SDK no longer has (or with the wrong signature, or without
    awaiting it) fails here rather than in a user's session.
    """
    fake = sdk_fake()
    fake.get_fulcra_userid.return_value = FAKE_USER_ID
    monkeypatch.setattr(tools_module, "get_async_fulcra_object", serving(lambda: fake))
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


def _no_network(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"tests may not reach the network: {request.method} {request.url}", request=request)


def serving(make):
    """A stand-in for ``get_async_fulcra_object`` giving tools ``make()``
    (``fake_fulcra``, ``real_sdk``, a per-account switch...); ``make`` is
    called each time, so a test can change accounts. Install it with
    ``monkeypatch.setattr(tools, "get_async_fulcra_object", serving(...))``."""

    async def get_async_fulcra_object():
        return make()

    return get_async_fulcra_object


def awaiting(operation):
    """``operation`` (a real client's, e.g. ``sdk.records.get``) as an
    ``async def``, so a fake's mock awaits it when it's the ``side_effect``."""

    async def call(*args, **kwargs):
        return await operation(*args, **kwargs)

    return call


def download(data: bytes, cls=None, **headers):
    """What ``files.download`` returns, for ``data``: a real ``FileDownload``
    (or ``cls``, a subclass) over a response with ``headers``."""
    from fulcra_api.client import FileDownload

    return (cls or FileDownload)(httpx.Response(200, content=data, headers=headers))


@pytest.fixture(autouse=True)
def _sdk_transport(monkeypatch):
    # A client the code under test builds itself fails rather than reaching
    # the Fulcra API; tests that need answers use real_sdk or fake_fulcra.
    def default_async_client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(_no_network), follow_redirects=True)

    monkeypatch.setattr(AsyncFulcraAPI, "_default_http_client", default_async_client)

    # The clients credentials.py builds share one HTTP client; a fresh one per
    # test, on the same no-network transport.
    from fulcra_mcp import credentials

    monkeypatch.setattr(credentials, "HTTP_TRANSPORT", httpx.MockTransport(_no_network))
    monkeypatch.setattr(credentials, "_async_http_clients", credentials.weakref.WeakKeyDictionary())

    # Uploads to storage use their own client (file_transfer.py); a test
    # that sends one fakes STORAGE_TRANSPORT or _put_chunk.
    from fulcra_mcp import file_transfer

    monkeypatch.setattr(file_transfer, "STORAGE_TRANSPORT", httpx.MockTransport(_no_network))
    monkeypatch.setattr(file_transfer, "_storage_clients", file_transfer.weakref.WeakKeyDictionary())


def http_error(code: int, body: bytes = b"", reason: str = "error") -> FulcraAPIError:
    """The error fulcra-api raises for an HTTP error status."""
    return FulcraAPIError(code, reason, body=body, url="https://api.fulcradynamics.com/data")


# --- a real fulcra-api client with a fake network ------------------------------


def _unsigned_jwt(claims: dict) -> str:
    import base64
    import json

    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims)}.synthetic"


# The access token real_sdk logs in with: unsigned, naming FAKE_USER_ID.
SYNTHETIC_TOKEN = _unsigned_jwt({"fulcradynamics.com/userid": FAKE_USER_ID})


def real_sdk(handler) -> AsyncFulcraAPI:
    """A real ``AsyncFulcraAPI``, logged in with a synthetic token, whose requests
    ``handler(request: httpx.Request) -> httpx.Response`` answers. Tests that
    check what the SDK actually sends use it instead of ``fake_fulcra``."""
    from datetime import UTC, datetime, timedelta

    from fulcra_api.credentials import FulcraCredentials

    return AsyncFulcraAPI(
        credentials=FulcraCredentials(
            access_token=SYNTHETIC_TOKEN,
            access_token_expiration=datetime.now(UTC) + timedelta(hours=1),
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True),
    )


def sdk_answer(result) -> httpx.Response:
    """The response for what a fake API endpoint returned: JSON for a dict or
    list, the bytes or text as they are, or an HTTP error for a
    ``FulcraAPIError`` (returned or raised)."""
    if isinstance(result, FulcraAPIError):
        return httpx.Response(result.status_code, content=result.body or b"")
    if isinstance(result, httpx.Response):
        return result
    if isinstance(result, (bytes, str)):
        return httpx.Response(200, content=result.encode() if isinstance(result, str) else result)
    return httpx.Response(200, json=result)


def sdk_backed_by(backend) -> AsyncFulcraAPI:
    """``real_sdk`` answering with ``backend(path, query)`` (``query`` the
    request's query parameters as a dict), which may raise ``FulcraAPIError``."""

    def handle(request: httpx.Request) -> httpx.Response:
        try:
            return sdk_answer(backend(request.url.path, dict(request.url.params)))
        except FulcraAPIError as e:
            return sdk_answer(e)

    return real_sdk(handle)


# fulcra-api's client methods by namespace, and the flat names they had
# before 0.2: ``catalog.resolve`` was ``resolve_data_type``, and so on.
SDK_FLAT_NAMES = {
    'catalog': {'list': 'v1_catalog', 'resolve': 'resolve_data_type', 'schema': 'v1_catalog_schema'},
    'data_types': {'create_annotation': 'create_annotation', 'delete_annotation': 'delete_annotation', 'restore_annotation': 'restore_annotation', 'update': 'update_data_type'},
    'files': {'delete': 'delete_file', 'download': 'download_file', 'get_version': 'get_file_by_version', 'list': 'list_files', 'resolve': 'resolve_filepath', 'restore': 'restore_file', 'upload': 'upload_file'},
    'groups': {'create': 'create_group', 'delete': 'delete_group', 'get': 'get_group', 'join': 'join_group', 'leave': 'leave_group', 'list': 'get_groups'},
    'records': {'query': 'fulcra_v1_records', 'upload': 'record_data_type', 'validate': 'validate_records'},
    'shares': {'create': 'create_datashare', 'delete': 'delete_datashare', 'leave': 'delete_dataset_permission', 'list_incoming': 'get_shared_datasets', 'list_outgoing': 'get_datashares'},
    'tags': {'create_many': 'create_tags'},
    'user': {'info': 'get_user_info'},
}


class _Namespace:
    """One of a hand-written fake's namespaces, async as on
    ``AsyncFulcraAPI``: awaiting ``fake.catalog.resolve(...)`` gives what
    ``fake.resolve_data_type(...)`` returns, looked up when called (so a test
    can replace the fake's method). ``extra`` methods are ``async def``s
    taking the client first."""

    def __init__(self, client, names: dict, extra: dict):
        self._client, self._names, self._extra = client, names, extra

    def __getattr__(self, name):
        if name in self._extra:
            return functools.partial(self._extra[name], self._client)
        if name in self._names:
            flat = getattr(self._client, self._names[name])

            async def call(*args, **kwargs):
                return flat(*args, **kwargs)

            return call
        raise AttributeError(f"{type(self._client).__name__} fakes no {name}")


class _NamespaceOf:
    def __init__(self, names: dict, extra: dict):
        self.names, self.extra = names, extra

    def __get__(self, client, owner=None):
        return self if client is None else _Namespace(client, self.names, self.extra)


def sdk_namespaces(cls):
    """Class decorator for a hand-written fake client written with
    fulcra-api's old flat method names (``resolve_data_type``...): gives it
    the namespaces the code calls (``fake.catalog.resolve``), each method
    forwarding to the fake's flat one. A namespace isn't added if the class
    defines the name itself."""
    for space, names in SDK_FLAT_NAMES.items():
        if space not in vars(cls):
            extra = {"resolve_ids": _made_up_ids} if space == "user" else {}
            setattr(cls, space, _NamespaceOf(names, extra))
    return cls


async def _made_up_ids(client, users):
    """``user.resolve_ids`` for a fake: any made-up user is taken as an ID."""
    return list(users)


def records_from(read):
    """A ``records`` namespace for a hand-written fake client, as a class
    attribute: ``client.records.get(entry, start, end, ...)`` returns
    ``read(client, entry, start, end, ...)``; its other methods forward to the
    fake's flat ones, as with ``sdk_namespaces``."""

    async def get(client, *args, **kwargs):
        return read(client, *args, **kwargs)

    return _NamespaceOf(SDK_FLAT_NAMES["records"], {"get": get})


def validate_for_real(fake) -> None:
    """Have ``fake`` (a ``fake_fulcra``) validate records with fulcra-api's
    own validation, against the schema in ``fake.catalog.schema``."""

    def schema_server(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path.endswith("/schema"), request.url
        return httpx.Response(200, json=fake.catalog.schema.return_value)

    sdk = real_sdk(schema_server)
    fake.records.validate.side_effect = awaiting(sdk.records.validate)


def sdk_through(fake) -> AsyncFulcraAPI:
    """A real ``AsyncFulcraAPI`` that sends what it builds to ``fake``'s flat
    methods, for fakes written against them (as fulcra-api's helpers called
    them before 0.2): creating a v1 data type calls
    ``fake.create_data_type(base, body)`` and reading v1 records calls
    ``fake.records.query(query, owner)``. The SDK's own
    request building and validation still run.

    Give a fake the namespaces with ``use_sdk_through``."""
    import json

    async def server(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        if request.method == "POST" and path.startswith("/input/v1/data_type/"):
            base = path.removeprefix("/input/v1/data_type/")
            return httpx.Response(200, json=fake.create_data_type(base, json.loads(request.content)))
        if request.method == "GET" and path == "/data/v1/records":
            answer = await fake.records.query(params["q"], params.get("fulcra_userid"))
            return httpx.Response(200, content=answer.encode() if isinstance(answer, str) else answer)
        raise AssertionError(f"sdk_through has no fake for {request.method} {path}")

    sdk = real_sdk(server)
    # The owner scope (whose records these are) comes from the fake's account.
    sdk.get_fulcra_userid = fake.get_fulcra_userid
    return sdk


def use_sdk_through(fake, *, records: bool = True) -> None:
    """Route ``fake``'s ``data_types.create`` (and ``records.get``, unless
    ``records`` is false) through ``sdk_through(fake)``. A ``fake_fulcra``
    keeps its namespace mocks, so calls can still be checked; a hand-written
    fake keeps its other methods (see ``sdk_namespaces``)."""
    sdk = sdk_through(fake)
    if isinstance(getattr(fake, "data_types", None), unittest.mock.NonCallableMock):
        fake.data_types.create.side_effect = awaiting(sdk.data_types.create)
        if records:
            fake.records.get.side_effect = awaiting(sdk.records.get)
    else:
        async def create(client, *args, **kwargs):
            return await sdk.data_types.create(*args, **kwargs)

        async def get(client, *args, **kwargs):
            return await sdk.records.get(*args, **kwargs)

        fake.data_types = _Namespace(fake, SDK_FLAT_NAMES["data_types"], {"create": create})
        if records:
            fake.records = _Namespace(fake, SDK_FLAT_NAMES["records"], {"get": get})
