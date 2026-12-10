"""Callback verification against an offline receiver."""

import base64
import hashlib
import hmac
import json

import httpx
import pytest

from fulcra_mcp import callback_verification
from fulcra_mcp.callback_verification import CallbackError, verify

SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
URL = "https://93.184.215.14/callback"  # public, so no DNS lookup


@pytest.fixture
def receiver(monkeypatch):
    """``receiver(reply)`` answers challenges with ``reply(request, challenge)``."""
    from key_value.aio.stores.memory import MemoryStore

    store = MemoryStore()
    monkeypatch.setattr(callback_verification, "_store", lambda: store)
    requests = []

    def install(reply):
        def handle(request):
            requests.append(request)
            return reply(request, json.loads(request.content)["challenge"])

        monkeypatch.setattr(callback_verification, "TRANSPORT", httpx.MockTransport(handle))
        return requests

    return install


def echo(request, challenge):
    return httpx.Response(200, json={"challenge": challenge})


async def test_signed_challenge_is_cached_per_secret(receiver):
    requests = receiver(echo)
    await verify("owner", "sub-1", URL, SECRET)
    await verify("owner", "sub-2", URL, SECRET)
    assert len(requests) == 1

    request = requests[0]
    assert request.headers["X-MCP-Subscription-Id"] == "sub-1"
    assert json.loads(request.content)["type"] == "verification"
    signed = f"{request.headers['webhook-id']}.{request.headers['webhook-timestamp']}.".encode()
    mac = hmac.new(b"k" * 32, signed + request.content, hashlib.sha256).digest()
    assert request.headers["webhook-signature"] == "v1," + base64.b64encode(mac).decode()

    await verify("owner", "sub-1", URL, "whsec_" + base64.b64encode(b"n" * 32).decode())
    await verify("another owner", "sub-1", URL, SECRET)
    assert len(requests) == 3


async def test_connects_to_the_checked_address_with_the_original_host(receiver, monkeypatch):
    async def resolve(host, port):
        assert (host, port) == ("hooks.example.com", 443)
        return "93.184.215.14"

    monkeypatch.setattr(callback_verification, "_public_address", resolve)
    requests = receiver(echo)
    await verify("owner", "sub", "https://hooks.example.com/callback", SECRET)
    assert requests[0].url.host == "93.184.215.14"
    assert requests[0].headers["Host"] == "hooks.example.com"
    assert requests[0].extensions["sni_hostname"] == "hooks.example.com"


@pytest.mark.parametrize(
    "reply,reason",
    [
        (lambda r, c: httpx.Response(200, json={"challenge": "wrong"}), "challenge_failed"),
        (lambda r, c: httpx.Response(200, json=[c]), "challenge_failed"),
        (lambda r, c: httpx.Response(302, headers={"Location": "/elsewhere"}), "challenge_failed"),
        (lambda r, c: httpx.Response(200, content=b'{"challenge":"' + b"x" * 8192 + b'"}'), "challenge_failed"),
        (lambda r, c: httpx.Response(404), "http_4xx"),
        (lambda r, c: httpx.Response(500), "http_5xx"),
    ],
)
async def test_failed_challenges_are_not_cached(receiver, reply, reason):
    requests = receiver(reply)
    for _ in range(2):
        with pytest.raises(CallbackError) as error:
            await verify("owner", "sub", URL, SECRET)
        assert error.value.reason == reason
    assert len(requests) == 2


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "10.0.0.1", "100.64.0.1", "169.254.169.254", "[::1]", "[::ffff:10.0.0.1]", "[fd00::1]", "224.0.0.1"],
)
async def test_non_public_addresses_are_refused(receiver, host):
    requests = receiver(echo)
    with pytest.raises(CallbackError) as error:
        await verify("owner", "sub", f"https://{host}/callback", SECRET)
    assert error.value.reason == "connection_refused"
    assert requests == []
