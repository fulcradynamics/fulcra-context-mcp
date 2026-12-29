"""OAuth for the hosted server: FastMCP's ``OIDCProxy`` in front of Fulcra's Auth0.

MCP clients see an OAuth server with dynamic client registration; upstream,
the proxy runs an ordinary authorization-code + PKCE login against Fulcra's
pre-registered Auth0 app. It keeps the user's Auth0 tokens, refreshes them
itself, and hands clients only its own signed JWTs.

What the proxy remembers (logins in progress, Auth0 tokens, JWT-to-Auth0
mappings) lives in one ``AsyncKeyValue`` store:

* **Valkey** when ``VALKEY_HOST`` is set: shared by every instance, so a login
  can start on one and finish on another and a refresh on one is seen by all;
* otherwise **files** under ``state_path/oauth``, for a single instance.

That store is Fernet-encrypted at rest (it holds Auth0 refresh tokens). The
encryption and JWT signing keys come from config, so a restart or deploy keeps
every client signed in.

Registered clients are the exception: they stay where the previous provider
kept them, as plain ``state_path/<client_id>.json`` files (client_store.py), so
clients registered before the switch keep working and none can be lost with
Valkey.

A tool call's ``get_access_token().token`` is the user's current Auth0 access
token; ``credentials.get_async_fulcra_object`` calls the Fulcra API with it. A
download or upload link acts for its login later, without an MCP token, by
keeping the proxy's id for that login's Auth0 tokens (the "grant id") and
looking them up with ``upstream_access_token``.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit

import structlog
from cryptography.fernet import Fernet
from fastmcp.server.auth.jwt_issuer import derive_jwt_key
from fastmcp.server.auth.oidc_proxy import OIDCProxy
from key_value.aio.protocols import AsyncKeyValue
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from key_value.aio.wrappers.routing import CollectionRoutingWrapper

from .client_store import LegacyClientFileStore
from .settings import Settings, settings

logger = structlog.getLogger(__name__)

# Scopes MCP clients may ask for (and are offered in discovery), and the ones
# every access token must carry. They match what Fulcra's own login requests.
OIDC_SCOPES = ["openid", "profile", "name", "email"]
REQUIRED_SCOPES = ["openid"]
# Always asked of Auth0 on top of what the client asked for: offline_access so
# Auth0 issues a refresh token, and the rest so the login matches Fulcra's own.
UPSTREAM_SCOPES = [*OIDC_SCOPES, "offline_access"]

# The OAuth flow sends the user back here. Unchanged from the earlier provider, so the
# OAuth app's allowed callback URLs still match.
CALLBACK_PATH = "/callback"

# Refresh the user's access token this long before it expires, so a tool call
# never starts with a token that runs out mid-request.
REFRESH_MARGIN_SECONDS = 120

_STORAGE_KEY_SALT = "fulcra-context-mcp-oauth-storage-v1"

# The collection FastMCP's OAuthProxy keeps registered clients in (its
# ``_client_store`` default). tests/test_oauth.py fails if that ever changes.
CLIENTS_COLLECTION = "mcp-oauth-proxy-clients"


class FulcraOIDCProxy(OIDCProxy):
    """``OIDCProxy`` that always asks Auth0 for a refresh token, and can find
    a login's Auth0 token without an MCP request (for file links)."""

    async def authorize(self, client, params) -> str:
        """Accept an RFC 8707 resource naming any of this server's endpoints.

        One proxy serves every MCP mount (/mcp, /openai/mcp, ...) and each
        mount's protected-resource metadata names its own URL, so spec-following
        clients ask for that. The proxy itself knows a single resource URL and
        would refuse the rest; all mounts take the same tokens, so map any
        resource on this server's origin to it. Other origins are still refused.
        """
        resource = getattr(params, "resource", None)
        if resource and self._resource_url and _same_origin(str(resource), str(self.base_url)):
            params = params.model_copy(update={"resource": str(self._resource_url)})
        return await super().authorize(client, params)

    def _build_upstream_authorize_url(
        self, txn_id: str, transaction: dict[str, Any]
    ) -> str:
        scopes = list(transaction.get("scopes") or self.required_scopes or [])
        scopes += [s for s in UPSTREAM_SCOPES if s not in scopes]
        return super()._build_upstream_authorize_url(
            txn_id, {**transaction, "scopes": scopes}
        )

    async def grant_id_for_bearer(self, bearer: str) -> str | None:
        """The grant (one login's Auth0 tokens) an MCP access token stands for.

        Stable across MCP token refreshes, which issue new JWTs for the same
        Auth0 tokens, so it identifies one sign-in of one client."""
        try:
            payload = self.jwt_issuer.verify_token(bearer)
        except Exception:
            return None
        mapping = await self._jti_mapping_store.get(key=payload["jti"])
        return mapping.upstream_token_id if mapping else None

    async def upstream_access_token(self, grant_id: str) -> tuple[str, float] | None:
        """``(access_token, expires_at)`` for a grant, refreshed first if it is
        about to expire, or ``None`` if the grant is gone or can't be renewed.

        The same refresh the proxy runs for MCP requests, under the same lock,
        for callers that hold a grant id rather than an MCP token."""
        tokens = await self._upstream_token_store.get(key=grant_id)
        if tokens is None:
            return None
        if tokens.expires_at - time.time() < REFRESH_MARGIN_SECONDS and tokens.refresh_token:
            async with self._get_refresh_lock(grant_id):
                # Another request may have refreshed it while we waited.
                tokens = await self._upstream_token_store.get(key=grant_id) or tokens
                if tokens.expires_at - time.time() < REFRESH_MARGIN_SECONDS:
                    try:
                        tokens = await self._try_transparent_refresh(tokens)
                    except Exception as exc:
                        logger.warning("upstream_refresh_failed", error=str(exc))
                        # Another instance may have rotated the refresh token.
                        tokens = await self._upstream_token_store.get(key=grant_id) or tokens
        if tokens.expires_at <= time.time():
            return None
        return tokens.access_token, tokens.expires_at


def _same_origin(a: str, b: str) -> bool:
    pa, pb = urlsplit(a), urlsplit(b)
    return (pa.scheme, pa.netloc.lower()) == (pb.scheme, pb.netloc.lower())


def _fernet(cfg: Settings) -> Fernet:
    """Explicit key if given, else one derived from the JWT signing key so it
    is just as stable across restarts."""
    if cfg.oauth_storage_encryption_key is not None:
        return Fernet(cfg.oauth_storage_encryption_key.get_secret_value().encode())
    assert cfg.jwt_signing_key is not None
    return Fernet(
        derive_jwt_key(
            high_entropy_material=cfg.jwt_signing_key.get_secret_value(),
            salt=_STORAGE_KEY_SALT,
        )
    )


def storage_backend(cfg: Settings) -> str:
    if cfg.oauth_storage is not None:
        return cfg.oauth_storage
    return "valkey" if cfg.valkey_host else "file"


def _raw_store(cfg: Settings) -> AsyncKeyValue:
    backend = storage_backend(cfg)
    if backend == "valkey":
        from .valkey_store import build_valkey_store

        return build_valkey_store(cfg)
    if backend == "memory":
        from key_value.aio.stores.memory import MemoryStore

        return MemoryStore()

    from key_value.aio.stores.filetree import (
        FileTreeStore,
        FileTreeV1CollectionSanitizationStrategy,
        FileTreeV1KeySanitizationStrategy,
    )

    directory = (cfg.state_path / "oauth").resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileTreeStore(
        data_directory=directory,
        key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(directory),
        collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(directory),
    )


def build_client_storage(cfg: Settings) -> AsyncKeyValue:
    """The store for all of the proxy's state: encrypted, except registered
    clients, which are plain files in ``state_path`` (see client_store.py)."""
    backend = storage_backend(cfg)
    if backend == "memory":
        logger.warning("oauth_storage_ephemeral", hint="clients must sign in again after a restart")
    logger.info(
        "oauth_storage_configured",
        backend=backend,
        valkey_auth=("iam" if cfg.valkey_iam_auth else "none") if backend == "valkey" else None,
        valkey_tls=cfg.valkey_tls if backend == "valkey" else None,
        location=(
            f"{cfg.valkey_host}:{cfg.valkey_port}" if backend == "valkey"
            else str(cfg.state_path / "oauth") if backend == "file"
            else "memory"
        ),
        client_storage=str(cfg.state_path) if backend != "memory" else "memory",
    )
    encrypted = FernetEncryptionWrapper(
        key_value=_raw_store(cfg),
        fernet=_fernet(cfg),
        # An entry that no longer decrypts (a changed key) reads as missing:
        # the client signs in again instead of the server failing.
        raise_on_decryption_error=False,
    )
    if backend == "memory":
        return encrypted
    # Above the encryption, so client files stay plain JSON.
    return CollectionRoutingWrapper(
        collection_map={CLIENTS_COLLECTION: LegacyClientFileStore(cfg.state_path)},
        default_store=encrypted,
    )


def check_hosted_settings(cfg: Settings) -> None:
    missing = [
        name.upper()
        for name in ("oidc_server_url", "oidc_client_id", "fulcra_oidc_domain", "fulcra_api", "jwt_signing_key")
        if getattr(cfg, name) is None
    ]
    if missing:
        raise RuntimeError(
            "The hosted server needs these environment variables: " + ", ".join(missing)
        )


def build_oauth_provider(cfg: Settings) -> FulcraOIDCProxy | None:
    """The hosted server's OAuth provider; ``None`` for a local stdio server,
    which has no network surface and signs in with the device flow instead.

    Fetches Auth0's discovery document, so it makes a network request."""
    if not cfg.hosted:
        return None
    check_hosted_settings(cfg)
    domain = cfg.fulcra_oidc_domain.removeprefix("https://").rstrip("/")
    base_url = cfg.oidc_server_url.rstrip("/")
    provider = FulcraOIDCProxy(
        config_url=f"https://{domain}/.well-known/openid-configuration",
        client_id=cfg.oidc_client_id,
        client_secret=cfg.oidc_client_secret.get_secret_value() if cfg.oidc_client_secret else None,
        audience=cfg.fulcra_api,
        # Open Auth0's sign-up screen, which links to sign-in.
        extra_authorize_params={"screen_hint": "signup"},
        base_url=base_url,
        redirect_path=CALLBACK_PATH,
        required_scopes=REQUIRED_SCOPES,
        valid_scopes=OIDC_SCOPES,
        client_storage=build_client_storage(cfg),
        jwt_signing_key=cfg.jwt_signing_key.get_secret_value(),
        # Auth0 sees only our shared app. Require approval for the actual MCP
        # client and bind the callback to the approving browser on every login.
        require_authorization_consent=True,
        # Auth0 would read an RFC 8707 resource as the API to issue a token
        # for, overriding the audience; the token is for the Fulcra API.
        forward_resource=False,
        token_expiry_threshold_seconds=REFRESH_MARGIN_SECONDS,
    )
    logger.info(
        "oauth_configured",
        issuer=domain,
        base_url=base_url,
        upstream_client="confidential" if cfg.oidc_client_secret else "public (PKCE)",
        consent="always",
    )
    return provider


oauth_provider = build_oauth_provider(settings)
