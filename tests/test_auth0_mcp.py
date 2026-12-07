"""AUTH_MODE=auth0_mcp: Auth0-issued MCP tokens, passed through to the Fulcra API."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.auth0 import Auth0JWTVerifier
from fastmcp.server.auth.providers.jwt import RSAKeyPair

from fulcra_mcp import auth0_mcp, credentials
from fulcra_mcp.settings import settings

ISSUER = "https://tenant.example.auth0.com/"
ORIGIN = "https://mcp.example.com"


@pytest.fixture
def auth0_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "fulcra_environment", "hosted")
    monkeypatch.setattr(settings, "auth_mode", "auth0_mcp")
    monkeypatch.setattr(settings, "oidc_server_url", ORIGIN)
    monkeypatch.setattr(settings, "state_path", tmp_path)


def _token(value="mcp-jwt", sub="auth0|u1", exp_in=3600):
    exp = int(time.time()) + exp_in
    return SimpleNamespace(
        token=value, client_id="c", expires_at=exp, claims={"sub": sub, "exp": exp})


def test_tool_calls_send_the_mcp_token(auth0_mode, monkeypatch):
    token = _token()
    monkeypatch.setattr(credentials, "get_access_token", lambda: token)
    fulcra = credentials.get_fulcra_object()
    assert isinstance(fulcra, auth0_mcp.PassThroughFulcraAPI)
    assert fulcra.fulcra_credentials.access_token == "mcp-jwt"
    assert int(fulcra.fulcra_credentials.access_token_expiration.timestamp()) == token.claims["exp"]
    # A refresh (e.g. after a 401) keeps the still-valid token.
    fulcra.refresh_credentials()
    assert fulcra.fulcra_credentials.access_token == "mcp-jwt"


def test_expired_token_asks_to_reconnect(auth0_mode):
    fulcra = auth0_mcp.PassThroughFulcraAPI(_token(exp_in=-10))
    assert fulcra.refresh_access_token() is False
    with pytest.raises(ToolError, match="Reconnect"):
        fulcra.refresh_credentials()


def test_file_link_grant_holds_the_token(auth0_mode, monkeypatch):
    monkeypatch.setattr(credentials.oauth_provider, "grant_credentials", {})
    monkeypatch.setattr(credentials, "get_access_token", lambda: _token())
    grant_id = credentials.current_grant_id()
    assert grant_id == auth0_mcp.grant_id_for("auth0|u1")
    assert (settings.state_path / "grants" / f"{grant_id}.json").exists()
    # A newer token for the same user replaces it.
    monkeypatch.setattr(credentials, "get_access_token", lambda: _token("newer"))
    assert credentials.current_grant_id() == grant_id
    assert credentials.oauth_provider.reload_grant(grant_id).access_token == "newer"


def test_one_audience_for_the_host(auth0_mode):
    keys = RSAKeyPair.generate()
    verifier = Auth0JWTVerifier(
        public_key=keys.public_key, issuer=ISSUER, audience=auth0_mcp.mcp_audiences())
    jwt = keys.create_token(subject="auth0|u1", issuer=ISSUER, audience=f"{ORIGIN}/")
    assert asyncio.run(verifier.verify_token(jwt)) is not None
    for other in (f"{ORIGIN}/mcp", "https://api.example.com/"):
        jwt = keys.create_token(issuer=ISSUER, audience=other)
        assert asyncio.run(verifier.verify_token(jwt)) is None, other
