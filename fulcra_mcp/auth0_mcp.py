"""Hosted auth with Auth0 as the MCP authorization server (``AUTH_MODE=auth0_mcp``).

Auth0 runs the whole OAuth flow for MCP clients (dynamic client registration or
CIMD, login, consent, refresh) and issues JWT access tokens whose ``aud`` is the
MCP endpoint URL the client connected to. This server only verifies those
tokens (``Auth0MCPProvider``) and keeps no OAuth state or secrets of its own.

Tool calls send the same token on to the Fulcra API, so the API gateway must
accept the MCP resource URLs (``mcp_audiences``) as audiences, alongside its own.

Every MCP endpoint on this host is one resource, the origin with a trailing
slash (e.g. ``https://mcp.fulcradynamics.com/``). Auth0 setup this needs: the
"Resource Parameter Compatibility Profile" enabled on the tenant, and one API
with that identifier, so a client's ``resource`` becomes the token's ``aud``. Any claim the Fulcra API relies on
(added by a post-login Action, say) must be added for those APIs too.
"""

import hashlib
from datetime import UTC, datetime
from functools import cache

import structlog
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.oidc_proxy import OIDCConfiguration
from fastmcp.server.auth.providers.auth0 import Auth0JWTVerifier, Auth0MCPProvider
from fulcra_api.core import FulcraAPI
from fulcra_api.credentials import FulcraCredentials
from pydantic import AnyHttpUrl

from .public_url import public_origin
from .settings import settings
from .user_agent import fulcra_api_kwargs

logger = structlog.getLogger(__name__)

SCOPES = ["openid", "profile", "email"]


TOKEN_EXPIRED = (
    "This connector's sign-in has expired. Reconnect the Fulcra connector "
    "(sign in again) and retry."
)


def enabled() -> bool:
    return settings.fulcra_environment != "stdio" and settings.auth_mode == "auth0_mcp"


def config_url() -> str:
    return settings.auth0_config_url or (
        f"https://{settings.fulcra_oidc_domain}/.well-known/openid-configuration"
    )


def mcp_audiences() -> list[str]:
    if settings.auth0_mcp_audiences:
        return settings.auth0_mcp_audiences
    # The whole host is one resource; clients send it with a trailing slash.
    return [public_origin() + "/"]


@cache
def _oidc_config() -> OIDCConfiguration:
    return OIDCConfiguration.get_oidc_configuration(
        AnyHttpUrl(config_url()), strict=None, timeout_seconds=10
    )


@cache
def auth_provider() -> Auth0MCPProvider:
    """The one provider shared by every endpoint. An explicit verifier, because
    the default binds ``aud`` to the mount path rather than the host."""
    oidc = _oidc_config()
    verifier = Auth0JWTVerifier(
        jwks_uri=str(oidc.jwks_uri),
        issuer=str(oidc.issuer),
        audience=mcp_audiences(),
        algorithm="RS256",
    )
    logger.info("auth0_mcp_enabled", issuer=str(oidc.issuer), audiences=mcp_audiences())
    return Auth0MCPProvider(
        config_url=config_url(),
        base_url=public_origin(),
        scopes_supported=SCOPES,
        token_verifier=verifier,
    )


def issuer() -> str:
    return str(_oidc_config().issuer).rstrip("/")


def credentials_for(token) -> FulcraCredentials:
    """Fulcra API credentials that are the verified MCP token itself."""
    exp = (getattr(token, "claims", None) or {}).get("exp") or token.expires_at
    return FulcraCredentials(
        access_token=token.token,
        access_token_expiration=datetime.fromtimestamp(exp, UTC) if exp else None,
    )


class PassThroughFulcraAPI(FulcraAPI):
    """A FulcraAPI on the MCP client's own token. There is no refresh token:
    the MCP client refreshes with Auth0 and the next call carries the new one."""

    def __init__(self, token, **kwargs):
        super().__init__(credentials=credentials_for(token), **fulcra_api_kwargs(), **kwargs)

    def refresh_credentials(self):
        # fulcra-api calls this on a 401 or a token close to expiry. A token
        # that hasn't expired is still the best there is; keep using it.
        if self.fulcra_credentials.is_expired():
            raise ToolError(TOKEN_EXPIRED)

    def refresh_access_token(self) -> bool:
        return not self.fulcra_credentials.is_expired()


def grant_id_for(sub: str) -> str:
    """A stable grant id per Auth0 user, for the file links that outlive the
    request (they look up credentials by grant id, not by MCP token)."""
    return "auth0-" + hashlib.sha256(sub.encode()).hexdigest()[:32]
