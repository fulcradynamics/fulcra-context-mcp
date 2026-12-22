"""Construct the FastAPI app that serves every MCP server over HTTP."""

from contextlib import AsyncExitStack, asynccontextmanager

import anyio.to_thread
import uvicorn
from fastapi import FastAPI
from fastmcp import FastMCP
from mcp.server.auth.routes import create_protected_resource_routes
from pydantic import AnyHttpUrl
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware

from .. import credentials, file_transfer
from ..oauth import oauth_provider
from ..servers.claude import CLAUDE_MCP_PATH
from ..servers.hermes import HERMES_MCP_PATH
from ..servers.openai import OPENAI_MCP_PATH
from ..settings import settings
from ..trace_context import TraceContextMiddleware, project_from_metadata
from .first_byte import FirstByteTiming, RequestLabels
from .middleware import (
    MCPErrorLoggingMiddleware,
    OpenAIWorkaroundMiddleware,
    PathFormChallengeMiddleware,
)
from .routes import router
from .telemetry import configure as configure_telemetry

# Mount path -> server name, most specific first; "/" must stay last.
MOUNTS = {
    OPENAI_MCP_PATH: "openai",
    CLAUDE_MCP_PATH: "claude",
    HERMES_MCP_PATH: "hermes",
    "/MCP": "fulcra",
    "/mcp": "fulcra",
    "/": "fulcra",
}
# The mounts clients connect to by name (everything but the "/" fallback).
MCP_MOUNTS = tuple(path for path in MOUNTS if path != "/")
MCP_RESOURCE_PATHS = tuple(path for mount in MCP_MOUNTS for path in (mount, mount + "/"))
MCP_PATHS = ("/", *MCP_RESOURCE_PATHS)

# CORS for browser-based clients.
CORS_MIDDLEWARE = [
    Middleware(
        CORSMiddleware,
        allow_origins=["*"],  # public server; auth is bearer-token, not cookies
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        # Starlette's "*" does not cover Authorization — list headers explicitly.
        allow_headers=[
            "mcp-protocol-version",
            "mcp-session-id",
            "Authorization",
            "Content-Type",
        ],
        # Browser JS must read the session id from the initialize response.
        expose_headers=["mcp-session-id"],
    )
]


def _protected_resource_routes():
    """RFC 9728 path-form discovery for the advertised endpoints.

    The fastmcp app is mounted at "/" so it only publishes the root-form
    document, which declares resource "<base>/". Clients that connect to
    <base>/mcp look for /.well-known/oauth-protected-resource/mcp first, and
    spec-strict ones compare the declared resource against the URL they
    connected to, so serve that document with the matching identifier.
    A server without an OAuth provider has nothing to discover.
    """
    if oauth_provider is None:
        return []
    return [
        route
        for path in MCP_RESOURCE_PATHS
        for route in create_protected_resource_routes(
            resource_url=AnyHttpUrl(f"{str(oauth_provider.base_url).rstrip('/')}{path}"),
            authorization_servers=[oauth_provider.issuer_url],
            scopes_supported=oauth_provider.client_registration_options.valid_scopes,
        )
    ]


def create(servers: dict[str, FastMCP]) -> FastAPI:
    """Mount each server's stateless streamable-HTTP app beside the extra routes.

    Stateless: every POST is self-contained, so nothing is lost when Cloud Run
    replaces or redeploys the instance, and there is no per-session state to
    leak (stateful sessions were never released - claude.ai never sends DELETE -
    and the resulting memory growth recycled the instance every day or two,
    which in turn broke users' stored Fulcra credentials; see
    docs/disconnect-diagnosis.md). GET (server-initiated SSE stream) is not
    served in this mode; clients treat the 405 as "unsupported" per the MCP
    spec. None of our tools need it.
    """
    telemetry = configure_telemetry()
    meter_provider = telemetry.config.get("meter_provider")
    if meter_provider is not None:
        for name in dict.fromkeys(MOUNTS.values()):
            servers[name].add_middleware(RequestLabels())

    asgi_apps = {
        name: servers[name].http_app(path="/", middleware=CORS_MIDDLEWARE, stateless_http=True)
        for name in dict.fromkeys(MOUNTS.values())
    }

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            async with AsyncExitStack() as stack:
                # Closed after the servers stop, so no request is still using them.
                stack.callback(credentials.close_http_client)
                stack.push_async_callback(credentials.close_async_http_client)
                stack.push_async_callback(file_transfer.close_storage_client)
                for asgi_app in asgi_apps.values():
                    await stack.enter_async_context(asgi_app.lifespan(app))
                yield
        finally:
            # Flush pending spans and metrics before Cloud Run stops the instance.
            await anyio.to_thread.run_sync(telemetry.shutdown)

    app = FastAPI(lifespan=lifespan, debug=True, telemetry=telemetry.config)
    # Explicit routes before the mounts, which would otherwise match first.
    app.include_router(router)
    app.router.routes.extend(_protected_resource_routes())
    for path, name in MOUNTS.items():
        app.mount(path, asgi_apps[name])

    app.add_middleware(
        OpenAIWorkaroundMiddleware,
        mounts=MCP_MOUNTS,
        register_paths=("/register", *(f"{mount}/register" for mount in MCP_MOUNTS)),
    )
    app.add_middleware(MCPErrorLoggingMiddleware, paths=MCP_PATHS)
    app.add_middleware(PathFormChallengeMiddleware, paths=MCP_RESOURCE_PATHS)
    if meter_provider is not None:
        # Outside the others, so its timing includes them.
        app.add_middleware(FirstByteTiming, meter_provider=meter_provider)
    # Added last, so it is outermost and every line logged for a request carries
    # its trace. Only JSON logs reach Cloud Logging as structured entries.
    if settings.log_format == "json":
        app.add_middleware(
            TraceContextMiddleware,
            project=settings.google_cloud_project or project_from_metadata(),
        )
    return app


def serve(app: FastAPI) -> None:
    settings.state_path.mkdir(parents=True, exist_ok=True)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=settings.port,
        access_log=settings.log_format != "json",
    )
