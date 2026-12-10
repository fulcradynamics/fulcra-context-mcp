"""Verify an MCP Events callback before subscribing it.

The receiver must echo a signed, single-use challenge. Requests go only to
public addresses, checked after resolution and then connected to directly, with
no redirects or proxies. Successful verifications are cached for an hour per
owner, URL and signing secret in the OAuth state store (Valkey when hosted), so
every instance shares them.
"""

import asyncio
import base64
import functools
import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import time
import uuid

import httpx

from .settings import settings
from .user_agent import user_agent

COLLECTION = "callback_verifications"
LIFETIME = 3600
MAX_RESPONSE = 4096
TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests replace the network


class CallbackError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@functools.cache
def _store():
    from .oauth import _raw_store

    return _raw_store(settings)


async def verify(owner: str, subscription_id: str, url: str, secret: str) -> None:
    """Raise ``CallbackError`` unless ``url`` echoes a challenge signed with ``secret``."""
    key = hashlib.sha256(json.dumps([owner, url, secret]).encode()).hexdigest()
    if await _store().get(key, collection=COLLECTION):
        return
    challenge = secrets.token_urlsafe(32)
    body = json.dumps({"type": "verification", "challenge": challenge}).encode()
    message_id = f"msg_verification_{uuid.uuid4().hex}"
    timestamp = str(int(time.time()))
    signing_key = base64.b64decode(secret.removeprefix("whsec_"))
    signature = hmac.new(
        signing_key, f"{message_id}.{timestamp}.".encode() + body, hashlib.sha256
    ).digest()
    status, response = await _post(
        url,
        body,
        {
            "Content-Type": "application/json",
            "User-Agent": user_agent(),
            "webhook-id": message_id,
            "webhook-timestamp": timestamp,
            "webhook-signature": "v1," + base64.b64encode(signature).decode(),
            "X-MCP-Subscription-Id": subscription_id,
        },
    )
    if status >= 400:
        raise CallbackError(f"http_{status // 100}xx")
    try:
        echoed = str(json.loads(response).get("challenge"))
    except (ValueError, AttributeError):
        echoed = ""
    if status >= 300 or not hmac.compare_digest(echoed.encode(), challenge.encode()):
        raise CallbackError("challenge_failed")
    await _store().put(key, {"verified": True}, collection=COLLECTION, ttl=LIFETIME)


async def _post(url: str, body: bytes, headers: dict) -> tuple[int, bytes]:
    target = httpx.URL(url)
    address = await _public_address(target.host, target.port or 443)
    try:
        async with httpx.AsyncClient(
            transport=TRANSPORT, trust_env=False, timeout=5
        ) as client:
            async with client.stream(
                "POST",
                target.copy_with(host=address),
                content=body,
                headers={**headers, "Host": target.netloc.decode()},
                extensions={"sni_hostname": target.host},
            ) as response:
                data = b""
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_RESPONSE:
                        raise CallbackError("challenge_failed")
                return response.status_code, data
    except httpx.TimeoutException:
        raise CallbackError("timeout") from None
    except httpx.ConnectError:
        raise CallbackError("connection_refused") from None
    except httpx.HTTPError:
        raise CallbackError("challenge_failed") from None


async def _public_address(host: str, port: int) -> str:
    try:
        found = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except socket.gaierror:
        raise CallbackError("connection_refused") from None
    addresses = [ipaddress.ip_address(info[4][0]) for info in found]
    if not addresses or not all(map(_public, addresses)):
        raise CallbackError("connection_refused")
    return str(addresses[0])


def _public(address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast
