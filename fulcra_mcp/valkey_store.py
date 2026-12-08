"""Valkey for the OAuth proxy's state: TLS, and optionally Google Cloud IAM.

TLS is on by default; Memorystore's certificates come from its own CA, given
in ``VALKEY_CA_CERT``.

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
from glide import (
    AdvancedGlideClientConfiguration,
    GlideClientConfiguration,
    NodeAddress,
    ServerCredentials,
    TlsAdvancedConfiguration,
)
from key_value.aio.stores.valkey import ValkeyStore

from .settings import Settings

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


def valkey_config(cfg: Settings, password: str | None = None) -> GlideClientConfiguration:
    if not cfg.valkey_host:
        raise ValueError("OAUTH_STORAGE=valkey needs VALKEY_HOST")
    advanced = None
    if cfg.valkey_tls and cfg.valkey_ca_cert:
        advanced = AdvancedGlideClientConfiguration(
            tls_config=TlsAdvancedConfiguration(
                root_pem_cacerts=cfg.valkey_ca_cert.get_secret_value().encode()
            )
        )
    return GlideClientConfiguration(
        addresses=[NodeAddress(host=cfg.valkey_host, port=cfg.valkey_port)],
        use_tls=cfg.valkey_tls,
        credentials=ServerCredentials(password=password) if password else None,
        advanced_config=advanced,
    )


def build_valkey_store(cfg: Settings, token: MetadataAccessToken | None = None) -> ValkeyStore:
    """The Valkey store for these settings. Connects on first use, so startup
    doesn't wait on Valkey."""
    if cfg.valkey_iam_auth:
        return IamValkeyStore(cfg, token or MetadataAccessToken())
    return ValkeyStore(config=valkey_config(cfg))


class IamValkeyStore(ValkeyStore):
    """A ``ValkeyStore`` that authenticates with the service account's token."""

    def __init__(self, cfg: Settings, token: MetadataAccessToken):
        self._settings = cfg
        self._iam_token = token
        self._sent_token: str | None = None
        # Replaced in _setup, once there is a token to sign in with.
        super().__init__(config=valkey_config(cfg))

    async def _setup(self) -> None:
        token = await self._iam_token.get()
        self._client_config = valkey_config(self._settings, password=token)
        await super()._setup()
        self._sent_token = token

    async def setup_collection(self, *, collection: str) -> None:
        # Every operation passes through here, after the client is connected.
        await super().setup_collection(collection=collection)
        token = await self._iam_token.get()
        if token != self._sent_token:
            await self._client.update_connection_password(token, immediate_auth=True)
            self._sent_token = token
