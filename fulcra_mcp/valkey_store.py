"""Valkey for the OAuth proxy's state, signed in with Google Cloud IAM.

Memorystore for Valkey with IAM authentication takes the service account's
OAuth access token as the ``AUTH`` password. On Cloud Run that token comes
from the metadata server and lasts about an hour, so the store:

* fetches one before connecting, and caches it until a few minutes before it
  expires (keeping the old one if the metadata server can't be reached
  meanwhile and it hasn't run out yet);
* before every operation, if the token has been renewed, hands it to the
  Valkey client and re-``AUTH``s its open connections with it, so they never
  outlive the token they signed in with and a reconnect uses a current one.

The check runs on each operation rather than on a timer: Cloud Run throttles
the CPU between requests, so a background task can't be counted on to run.
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import structlog
from glide import GlideClientConfiguration, NodeAddress, ServerCredentials
from key_value.aio.stores.valkey import ValkeyStore

logger = structlog.getLogger(__name__)

TOKEN_PATH = "/computeMetadata/v1/instance/service-accounts/default/token"
# Renew this long before the token expires (or halfway, for a short-lived one).
RENEW_BEFORE_SECONDS = 300
# After a failed fetch with a still-valid token in hand, wait this long before
# asking the metadata server again.
RETRY_SECONDS = 10


def _metadata_host() -> str:
    # The same override google-auth honours, for running against an emulator.
    return os.environ.get("GCE_METADATA_HOST", "metadata.google.internal")


class MetadataAccessToken:
    """The instance service account's access token, from the metadata server."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport
        self._token: str | None = None
        self._expires_at = 0.0  # time.monotonic()
        self._renew_at = 0.0
        self._lock = asyncio.Lock()

    def _fresh(self) -> bool:
        return self._token is not None and time.monotonic() < self._renew_at

    async def get(self) -> str:
        if self._fresh():
            return self._token
        async with self._lock:
            if not self._fresh():
                await self._renew()
        return self._token

    async def _renew(self) -> None:
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=5.0) as client:
                response = await client.get(
                    f"http://{_metadata_host()}{TOKEN_PATH}",
                    headers={"Metadata-Flavor": "Google"},
                )
                response.raise_for_status()
                body = response.json()
                token, lifetime = body["access_token"], float(body["expires_in"])
        except Exception as exc:
            now = time.monotonic()
            if self._token is None or now >= self._expires_at:
                raise
            logger.warning("valkey_iam_token_renewal_failed", exc_info=exc)
            self._renew_at = now + RETRY_SECONDS
            return
        now = time.monotonic()
        self._token = token
        self._expires_at = now + lifetime
        self._renew_at = now + max(lifetime - RENEW_BEFORE_SECONDS, lifetime / 2)
        logger.info("valkey_iam_token_renewed", expires_in=lifetime)


class IamValkeyStore(ValkeyStore):
    """A ``ValkeyStore`` that authenticates with the service account's token."""

    def __init__(self, *, host: str, port: int, token: MetadataAccessToken | None = None):
        self._address = NodeAddress(host=host, port=port)
        self._iam_token = token or MetadataAccessToken()
        self._sent_token: str | None = None
        # Replaced in _setup, once there is a token to sign in with.
        super().__init__(config=GlideClientConfiguration(addresses=[self._address]))

    async def _setup(self) -> None:
        token = await self._iam_token.get()
        self._client_config = GlideClientConfiguration(
            addresses=[self._address],
            credentials=ServerCredentials(password=token),
        )
        await super()._setup()
        self._sent_token = token

    async def setup_collection(self, *, collection: str) -> None:
        # Every operation passes through here, after the client is connected.
        await super().setup_collection(collection=collection)
        token = await self._iam_token.get()
        if token != self._sent_token:
            await self._client.update_connection_password(token, immediate_auth=True)
            self._sent_token = token
