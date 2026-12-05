"""Valkey with Google Cloud IAM auth: token caching and handing renewals to the client."""

import httpx
import pytest
from key_value.aio.stores.valkey import store as valkey_module

from fulcra_mcp import oauth, valkey_store
from fulcra_mcp.valkey_store import IamValkeyStore, MetadataAccessToken, build_valkey_store, valkey_config
from test_oauth import hosted_settings


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(valkey_store.time, "monotonic", c)
    return c


class MetadataServer:
    """Answers token requests with tok-1, tok-2, ...; fails while ``down``."""

    def __init__(self, expires_in=3599):
        self.expires_in = expires_in
        self.issued = 0
        self.down = False
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            return httpx.Response(503)
        self.issued += 1
        return httpx.Response(
            200,
            json={"access_token": f"tok-{self.issued}", "expires_in": self.expires_in, "token_type": "Bearer"},
        )


def token_source(server):
    return MetadataAccessToken(transport=httpx.MockTransport(server))


async def test_the_token_comes_from_the_metadata_server_and_is_cached(clock):
    server = MetadataServer()
    tokens = token_source(server)

    assert await tokens.get() == "tok-1"
    request = server.requests[0]
    assert request.headers["Metadata-Flavor"] == "Google"
    assert request.url == f"http://metadata.google.internal{valkey_store.TOKEN_PATH}"

    clock.now += 3000
    assert await tokens.get() == "tok-1"
    assert server.issued == 1


async def test_the_token_is_renewed_before_it_expires(clock):
    server = MetadataServer(expires_in=3600)
    tokens = token_source(server)
    await tokens.get()

    clock.now += 3600 - valkey_store.RENEW_BEFORE_SECONDS
    assert await tokens.get() == "tok-2"


async def test_a_short_lived_token_is_renewed_halfway(clock):
    server = MetadataServer(expires_in=200)
    tokens = token_source(server)
    await tokens.get()

    clock.now += 99
    assert await tokens.get() == "tok-1"
    clock.now += 1
    assert await tokens.get() == "tok-2"


async def test_an_unreachable_metadata_server_keeps_the_unexpired_token(clock):
    server = MetadataServer(expires_in=3600)
    tokens = token_source(server)
    await tokens.get()

    server.down = True
    clock.now += 3400
    assert await tokens.get() == "tok-1"
    # Doesn't ask again on every operation meanwhile.
    asked = len(server.requests)
    assert await tokens.get() == "tok-1"
    assert len(server.requests) == asked

    server.down = False
    clock.now += valkey_store.RETRY_SECONDS
    assert await tokens.get() == "tok-2"


async def test_without_a_usable_token_the_failure_is_raised(clock):
    server = MetadataServer(expires_in=3600)
    server.down = True
    with pytest.raises(httpx.HTTPStatusError):
        await token_source(server).get()

    server.down = False
    tokens = token_source(server)
    await tokens.get()
    server.down = True
    clock.now += 3600
    with pytest.raises(httpx.HTTPStatusError):
        await tokens.get()


async def test_the_metadata_host_can_be_overridden(clock, monkeypatch):
    monkeypatch.setenv("GCE_METADATA_HOST", "localhost:8080")
    server = MetadataServer()
    await token_source(server).get()
    assert server.requests[0].url.host == "localhost"
    assert server.requests[0].url.port == 8080


class FakeGlide:
    def __init__(self, config):
        self.config = config
        self.data = {}
        self.passwords = []

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, expiry=None):
        self.data[key] = value.encode()

    async def update_connection_password(self, password, immediate_auth=False):
        assert immediate_auth
        self.passwords.append(password)
        return "OK"

    async def close(self):
        pass


@pytest.fixture
def glide(monkeypatch):
    clients = []

    async def create(config):
        clients.append(FakeGlide(config))
        return clients[-1]

    monkeypatch.setattr(valkey_module, "_create_valkey_client", create)
    return clients


async def test_the_store_signs_in_with_the_token_and_reauths_when_it_is_renewed(clock, glide, tmp_path):
    server = MetadataServer(expires_in=3600)
    cfg = hosted_settings(tmp_path, valkey_host="10.0.0.5", valkey_iam_auth=True)
    store = build_valkey_store(cfg, token=token_source(server))

    await store.put(key="k", value={"v": 1}, collection="c")
    [client] = glide
    assert client.config.credentials.password == "tok-1"
    assert client.config.addresses[0].host == "10.0.0.5"

    # Within the token's life nothing is re-sent.
    clock.now += 1000
    assert await store.get(key="k", collection="c") == {"v": 1}
    assert client.passwords == []

    # A renewed token is handed to the client before the operation runs.
    clock.now += 3000
    assert await store.get(key="k", collection="c") == {"v": 1}
    assert client.passwords == ["tok-2"]
    await store.get(key="k", collection="c")
    assert client.passwords == ["tok-2"]
    assert len(glide) == 1


def test_iam_auth_is_selected_by_setting(tmp_path):
    from key_value.aio.stores.valkey import ValkeyStore

    plain = oauth._raw_store(hosted_settings(tmp_path, valkey_host="v"))
    assert type(plain) is ValkeyStore
    iam = oauth._raw_store(hosted_settings(tmp_path, valkey_host="v", valkey_iam_auth=True))
    assert isinstance(iam, IamValkeyStore)


def test_tls_is_on_by_default_with_the_configured_ca(tmp_path):
    pem = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    config = valkey_config(hosted_settings(tmp_path, valkey_host="v", valkey_ca_cert=pem))
    assert config.use_tls
    assert config.advanced_config.tls_config.root_pem_cacerts == pem.encode()

    # Without a CA the system trust store is used.
    assert valkey_config(hosted_settings(tmp_path, valkey_host="v")).use_tls


def test_tls_can_be_turned_off_for_a_local_valkey(tmp_path):
    config = valkey_config(hosted_settings(tmp_path, valkey_host="v", valkey_tls=False, valkey_ca_cert="x"))
    assert not config.use_tls
    assert config.advanced_config is None


async def test_the_iam_store_connects_over_tls(clock, glide, tmp_path):
    cfg = hosted_settings(tmp_path, valkey_host="v", valkey_iam_auth=True, valkey_ca_cert="pem")
    store = build_valkey_store(cfg, token=token_source(MetadataServer()))
    await store.put(key="k", value={"v": 1}, collection="c")
    [client] = glide
    assert client.config.use_tls
    assert client.config.advanced_config.tls_config.root_pem_cacerts == b"pem"
