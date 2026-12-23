"""The Fulcra API client a tool call acts through.

* **Hosted:** the OAuth proxy (oauth.py) has already checked the caller's
  MCP token and, if needed, refreshed the user's Auth0 token. The request's
  access token *is* that Auth0 token, so the client just sends it; it never
  refreshes on its own.
* **Local (stdio):** one user, whose credentials live in the same file the
  ``fulcra`` CLI uses (``~/.config/fulcra/credentials.json``). fulcra-api's
  ``CredentialsFile`` refreshes under a cross-process lock and saves the
  result, so this server's concurrent tool calls and any CLI command can
  share it without spending a rotated refresh token twice. With no usable
  credentials, the first tool call starts a device-code login.
"""

import asyncio
import http.cookiejar
import os
import sys
import weakref
import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

import anyio.to_thread
import httpx
import structlog
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from fulcra_api.client import AsyncFulcraAPI
from fulcra_api.credentials import FulcraCredentials
from fulcra_api.credentials_store import CredentialsFile
from fulcra_api.oidc import FulcraAuthUnavailable, FulcraReauthRequired
from mcp.server.auth.middleware.auth_context import get_access_token

from .oauth import oauth_provider
from .settings import settings
from .user_agent import user_agent_extra

logger = structlog.getLogger(__name__)

NOT_CONNECTED = (
    "This session is not connected to a Fulcra account. Reconnect the Fulcra "
    "connector (sign in again) and retry."
)
AUTH_UNAVAILABLE = (
    "Fulcra's sign-in service couldn't be reached to renew the session. Try "
    "again in a moment."
)


# ------------------------------------------------------- the HTTP client

HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests replace the network


def _http_client_options() -> dict:
    return {
        "transport": HTTP_TRANSPORT,
        "timeout": httpx.Timeout(
            settings.http_timeout_seconds,
            connect=min(10.0, settings.http_timeout_seconds),
        ),
        "follow_redirects": True,  # fulcra-api follows writes' 303s
        "cookies": http.cookiejar.CookieJar(
            http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
        ),
    }


# One async client per event loop: a connection pool belongs to the loop it
# was opened on (the server has one loop; some tests run several).
_async_http_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = (
    weakref.WeakKeyDictionary()
)


def async_http_client() -> httpx.AsyncClient:
    """The one HTTP client every Fulcra API client here sends through, so
    requests reuse pooled connections instead of each tool call opening its
    own (and never closing it).

    Shared by every user's requests on this event loop: it holds no
    credentials (fulcra-api sets Authorization and User-Agent per request)
    and keeps no cookies. API requests time out after
    ``settings.http_timeout_seconds``; fulcra-api's token requests and file
    uploads set their own timeouts."""
    loop = asyncio.get_running_loop()
    client = _async_http_clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(**_http_client_options())
        _async_http_clients[loop] = client
    return client


async def close_async_http_client() -> None:
    """Close this event loop's async client, if it has one (at shutdown)."""
    client = _async_http_clients.pop(asyncio.get_running_loop(), None)
    if client is not None:
        await client.aclose()


def _refuse(request: httpx.Request) -> httpx.Response:
    raise RuntimeError("Fulcra's blocking login methods aren't used here")


# AsyncFulcraAPI also opens a blocking client of its own, for the blocking
# login methods on its `oidc`, and never closes it. Logins and refreshes here
# run on the async client, so this one only refuses (and opens no connection).
_NO_BLOCKING_CLIENT = httpx.Client(transport=httpx.MockTransport(_refuse))


class _AsyncFulcraAPI(AsyncFulcraAPI):
    def _oidc_http_client(self) -> httpx.Client:
        return _NO_BLOCKING_CLIENT

    async def device_login(self, prompt) -> FulcraCredentials:
        """The device-code login, calling ``prompt(device_code, uri, code)``
        once there's a code to show. (``authorize`` prints to stdout, which
        carries the JSON-RPC stream in stdio mode.)"""
        return await self._run(self.oidc.device_flow_steps(prompt_callback=prompt))


def _async_client(**kwargs) -> AsyncFulcraAPI:
    return _AsyncFulcraAPI(
        http_client=async_http_client(), user_agent_extra=user_agent_extra(), **kwargs
    )


# ------------------------------------------------------------------ hosted


def _hosted_kwargs(access_token: str, expires_at: float | None) -> dict:
    creds = FulcraCredentials(
        access_token=access_token,
        access_token_expiration=(
            datetime.fromtimestamp(expires_at, UTC) if expires_at else None
        ),
    )
    return {
        "oidc_client_id": settings.oidc_client_id,
        "oidc_domain": settings.fulcra_oidc_domain,
        "oidc_audience": settings.fulcra_api,
        "credentials": creds,
    }


def _request_bearer() -> str | None:
    try:
        header = get_http_request().headers.get("authorization", "")
    except RuntimeError:
        return None
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


async def request_grant_id() -> str | None:
    """The login behind the current request: ``"stdio"`` for a local server,
    else the OAuth proxy's id for the user's Auth0 tokens, which outlives MCP
    token refreshes. ``None`` without a usable MCP token."""
    if not settings.hosted:
        return "stdio"
    bearer = _request_bearer()
    if bearer is None or oauth_provider is None:
        return None
    return await oauth_provider.grant_id_for_bearer(bearer)


async def fulcra_for_grant(grant_id: str) -> AsyncFulcraAPI | None:
    """A client acting for a login, for requests that carry no MCP token but
    name the grant they were made for (file links). ``None`` once that login
    has ended or can't be renewed."""
    if oauth_provider is None:
        return None
    found = await oauth_provider.upstream_access_token(grant_id)
    if found is None:
        return None
    return _hosted_async_api(*found)


# ------------------------------------------------------------------- stdio


def _get_credentials_path() -> Path:
    """The credentials file shared with the ``fulcra`` CLI."""
    xdg = os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
    return Path(xdg) / "fulcra" / "credentials.json"


def credentials_store() -> CredentialsFile:
    return CredentialsFile(_get_credentials_path())


def _load_stdio_credentials() -> FulcraCredentials | None:
    try:
        return credentials_store().load()
    except Exception as exc:
        logger.warning("stdio_credentials_unreadable", exc_info=exc)
        return None


# Device-code login runs as a background task, so the server keeps answering
# requests while the user signs in.
_login_task: asyncio.Task | None = None
_login_prompt: tuple[str, str] | None = None  # (uri, code)
# Why the last login attempt ended without credentials; reported once, then
# cleared so the next call starts a fresh attempt.
_login_error: str | None = None


async def _device_flow(prompt) -> FulcraCredentials:
    return await _async_client().device_login(prompt)


async def _run_stdio_login():
    global _login_task, _login_prompt, _login_error

    def prompt(device_code: str, uri: str, code: str):
        global _login_prompt
        _login_prompt = (uri, code)
        # Opening a browser can take a moment: off the event loop.
        asyncio.get_running_loop().run_in_executor(None, webbrowser.open_new_tab, uri)
        # stdout carries the JSON-RPC stream in stdio mode.
        print(
            f"Use your browser to log in to Fulcra. If a tab does not open "
            f"automatically, visit this URL: {uri}\n"
            f"Verify that the code displayed matches: {code}",
            file=sys.stderr,
        )

    error = None
    try:
        creds = await _device_flow(prompt)
        await anyio.to_thread.run_sync(_save_stdio_credentials, creds)
        logger.info("stdio_login_complete")
    except Exception as exc:
        # Expired, denied or timed out, or the login service is unreachable.
        error = str(exc) or type(exc).__name__
        logger.warning("stdio_login_error", exc_info=exc)
    finally:
        _login_task = None
        _login_prompt = None
        _login_error = error


def _save_stdio_credentials(creds: FulcraCredentials) -> None:
    store = credentials_store()
    with store.lock():
        store.save(creds)


def _stdio_login_pending() -> NoReturn:
    """Start (or join) the background device-code login and raise a ToolError
    saying where things stand. Never waits for the user."""
    global _login_task, _login_error
    if _login_task is None:
        error, _login_error = _login_error, None
        if error is not None:
            raise ToolError(
                f"Fulcra sign-in failed: {error}. Call this tool again "
                "to start a new sign-in."
            )
        _login_task = asyncio.get_running_loop().create_task(_run_stdio_login())
    if _login_prompt is None:
        raise ToolError(
            "Fulcra sign-in is starting; no login code is ready yet. Call "
            "this tool again in a few seconds."
        )
    uri, code = _login_prompt
    raise ToolError(
        f"Not signed in to Fulcra. Ask the user to open {uri} and confirm the "
        f"code {code}, then call this tool again. Sign-in finishes in the "
        "background."
    )


async def _stdio_fulcra() -> AsyncFulcraAPI:
    """A client on the shared credentials file, its token renewed up front.

    Built per call: the file is tiny, and reading it each time picks up a
    login made meanwhile by the CLI or the background device flow. The
    client keeps the file, so a refresh it needs later is saved for the CLI
    and the other tool calls."""
    creds = await anyio.to_thread.run_sync(_load_stdio_credentials)
    if creds is None or (creds.refresh_token is None and creds.is_expired()):
        _stdio_login_pending()
    api = _async_client(credentials=creds, credentials_store=credentials_store())
    try:
        await api.refresh_if_expiring()
    except FulcraReauthRequired:
        logger.info("stdio_reauth_required")
        _stdio_login_pending()
    except FulcraAuthUnavailable as exc:
        raise ToolError(AUTH_UNAVAILABLE) from exc
    return api


# ------------------------------------------------------------------- both


async def get_async_fulcra_object() -> AsyncFulcraAPI:
    """The Fulcra API client for the current tool call, on the shared HTTP
    client."""
    if not settings.hosted:
        return await _stdio_fulcra()
    token = get_access_token()
    if token is None:
        raise ToolError(NOT_CONNECTED)
    return _hosted_async_api(token.token, token.expires_at)


def _hosted_async_api(access_token: str, expires_at: float | None) -> AsyncFulcraAPI:
    """A client sending the access token the OAuth proxy gave this request."""
    return _async_client(**_hosted_kwargs(access_token, expires_at))
