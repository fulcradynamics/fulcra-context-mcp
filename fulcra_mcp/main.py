import hashlib
import json
import socket
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from mcp.server.auth.routes import create_protected_resource_routes
from pydantic import AnyHttpUrl
from starlette.datastructures import MutableHeaders
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware

from . import auth0_mcp, file_transfer, server_info
from .claude_endpoint import CLAUDE_MCP_PATH, create_claude_server
from .credentials import fulcra_for_grant
from .endpoint import create_server
from .hermes_endpoint import HERMES_MCP_PATH, create_hermes_server
from .logging_config import configure_logging
from .openai_endpoint import OPENAI_MCP_PATH, create_openai_server
from .provider import oauth_provider
from .public_url import PublicOriginMiddleware
from .settings import settings
from .trace_context import TraceContextMiddleware, project_from_metadata

configure_logging(settings.log_format)
logger = structlog.getLogger(__name__)

# The Fulcra client has no per-request timeout; bound every outbound request
# so a stalled upstream cannot hold a worker (or the event loop) forever.
socket.setdefaulttimeout(settings.http_timeout_seconds)


mcp = create_server()
openai_mcp = create_openai_server()
claude_mcp = create_claude_server()
hermes_mcp = create_hermes_server()

# Add CORS middleware for browser-based clients
cors_middleware = [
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

# Stateless: every POST is self-contained, so nothing is lost when Cloud Run
# replaces or redeploys the instance, and there is no per-session state to leak
# (stateful sessions were never released - claude.ai never sends DELETE - and
# the resulting memory growth recycled the instance every day or two, which in
# turn broke users' stored Fulcra credentials; see docs/disconnect-diagnosis.md).
# GET (server-initiated SSE stream) is not served in this mode; clients treat
# the 405 as "unsupported" per the MCP spec. None of our tools need it.
mcp_asgi_app = mcp.http_app(path="/", middleware=cors_middleware, stateless_http=True)
openai_asgi_app = openai_mcp.http_app(path="/", middleware=cors_middleware, stateless_http=True)
claude_asgi_app = claude_mcp.http_app(path="/", middleware=cors_middleware, stateless_http=True)
hermes_asgi_app = hermes_mcp.http_app(path="/", middleware=cors_middleware, stateless_http=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with (
        mcp_asgi_app.lifespan(_app),
        openai_asgi_app.lifespan(_app),
        claude_asgi_app.lifespan(_app),
        hermes_asgi_app.lifespan(_app),
    ):
        yield


app = FastAPI(lifespan=lifespan, debug=True)

STATIC_DIR = Path(__file__).parent / "static"


# Glama's directory verifies ownership of the hosted server by fetching this
# file. It is a single explicit route rather than a StaticFiles mount because
# the fastmcp app mounted at "/" serves the OAuth discovery documents under the
# same /.well-known prefix, and a mount there would shadow them.
@app.get("/.well-known/glama.json", include_in_schema=False)
async def glama_manifest() -> Response:
    return FileResponse(
        STATIC_DIR / ".well-known" / "glama.json", media_type="application/json"
    )


# Public token the OpenAI plugin portal checks to verify ownership of this
# domain. Each deployment sets its own via OPENAI_APPS_CHALLENGE.
@app.get("/.well-known/openai-apps-challenge", include_in_schema=False)
async def openai_apps_challenge() -> Response:
    if not settings.openai_apps_challenge:
        raise HTTPException(status_code=404)
    return Response(settings.openai_apps_challenge, media_type="text/plain")


# Listing icon for the MCP registry and connector directories (server.json
# points here). Self-hosted so the URL is stable; the marketing site's assets
# live on a hashed Webflow CDN path that changes whenever the image is replaced.
@app.get("/icon.png", include_in_schema=False)
async def icon() -> Response:
    return FileResponse(STATIC_DIR / "icon.png", media_type="image/png")


# The MCP Server Card (SEP-2127): static metadata a client can read before
# connecting, at the location the spec reserves (<streamable-http-url>/server-card).
# Built from server.json. An explicit route, so it's matched before the /mcp mount.
SERVER_CARD_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET",
    "Access-Control-Allow-Headers": "Content-Type, If-None-Match",
    "Access-Control-Expose-Headers": "ETag",
    "Cache-Control": "public, max-age=3600",
}


def _server_card_response() -> tuple[bytes, str]:
    body = json.dumps(server_info.server_card(), indent=2).encode()
    return body, '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


@app.get("/mcp/server-card", include_in_schema=False)
async def server_card(request: Request) -> Response:
    body, etag = _server_card_response()
    headers = {**SERVER_CARD_HEADERS, "ETag": etag}
    sent = {t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")}
    if etag in sent or "*" in sent:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type=server_info.SERVER_CARD_MEDIA_TYPE, headers=headers)


@app.options("/mcp/server-card", include_in_schema=False)
async def server_card_preflight() -> Response:
    return Response(status_code=204, headers=SERVER_CARD_HEADERS)


# RFC 9728 path-form discovery for the advertised endpoints. The fastmcp app
# is mounted at "/" so it only publishes the root-form document, which declares
# resource "<base>/". Clients that connect to <base>/mcp look for
# /.well-known/oauth-protected-resource/mcp first, and spec-strict ones compare
# the declared resource against the URL they connected to, so serve that
# document with the matching identifier.
MCP_MOUNTS = ("/mcp", "/MCP", OPENAI_MCP_PATH, CLAUDE_MCP_PATH, HERMES_MCP_PATH)
MCP_RESOURCE_PATHS = tuple(path for mount in MCP_MOUNTS for path in (mount, mount + "/"))

# With AUTH_MODE=auth0_mcp the whole host is one resource (one Auth0 API): only
# the root document is served (by Auth0MCPProvider), declaring the origin, and
# every 401 points at it. Clients accept a resource that is a path prefix of the
# URL they connected to, and request a token for it.
if not auth0_mcp.enabled():
    for _path in MCP_RESOURCE_PATHS:
        for _route in create_protected_resource_routes(
            resource_url=AnyHttpUrl(f"{str(oauth_provider.base_url).rstrip('/')}{_path}"),
            authorization_servers=[oauth_provider.issuer_url],
            scopes_supported=oauth_provider.client_registration_options.valid_scopes,
        ):
            app.router.routes.append(_route)


@app.get("/files/download/{token}")
def file_download(token: str) -> Response:
    """Serve a link made by read_file(as_link=True): the file, as an attachment.

    The link is the only credential, so it's short-lived; it acts for the login
    that made it."""
    target = file_transfer.download_link_target(token)
    if target is None:
        return Response(
            "This download link has expired. Ask your assistant for a new one.",
            status_code=410,
            media_type="text/plain",
        )
    creds = oauth_provider.reload_grant(target["grant_id"])
    if creds is None:
        return Response(
            "The Fulcra sign-in behind this link has ended. Reconnect Fulcra and ask for a new link.",
            status_code=410,
            media_type="text/plain",
        )
    try:
        fulcra = fulcra_for_grant(target["grant_id"], creds)
        upstream = fulcra.download_file(
            target["file_id"], fulcra_userid=target.get("fulcra_userid")
        )
    except Exception as exc:
        logger.warning("file_download_failed", exc_info=exc)
        return Response(
            "Couldn't fetch this file from Fulcra. Ask your assistant for a new link.",
            status_code=502,
            media_type="text/plain",
        )
    name = target["name"]
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "'")
    headers = {
        "Content-Disposition": (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{urllib.parse.quote(name)}"
        ),
        "Cache-Control": "no-store",
    }
    length = upstream.headers.get("Content-Length")
    if length:
        headers["Content-Length"] = length
    return StreamingResponse(
        iter(lambda: upstream.read(256 * 1024), b""),
        media_type=file_transfer.guess_content_type(name),
        headers=headers,
    )


@app.put("/files/upload/{token}")
async def file_upload(token: str, request: Request) -> Response:
    """Receive a file sent to a link made by write_file(encoding="upload_link"),
    e.g. with `curl -T report.xlsx <link>`. The link is the only credential, so
    it's short-lived; it acts for the login that made it."""

    def fulcra_for(grant_id: str):
        creds = oauth_provider.reload_grant(grant_id)
        if creds is None:
            raise file_transfer.LinkUploadError(
                410, "The Fulcra sign-in behind this link has ended. Reconnect Fulcra and ask for a new link."
            )
        return fulcra_for_grant(grant_id, creds)

    length = request.headers.get("content-length")
    try:
        result = await file_transfer.receive_link_upload(
            token,
            int(length) if length and length.isdigit() else None,
            request.stream(),
            fulcra_for,
        )
    except file_transfer.LinkUploadError as e:
        return Response(f"{e}\n", status_code=e.status, media_type="text/plain")
    except Exception as exc:
        logger.warning("file_link_upload_failed", exc_info=exc)
        return Response(
            "Couldn't save this file to Fulcra. Try again, or ask for a new link.\n",
            status_code=502,
            media_type="text/plain",
        )
    return Response(json.dumps(result) + "\n", media_type="application/json")


@app.get("/callback")
async def callback_handler(request: Request) -> Response:
    code = request.query_params.get("code")
    state = request.query_params.get("state")

    if not code or not state:
        raise HTTPException(400, "Missing code or state parameter")

    try:
        redirect_uri = await oauth_provider.handle_callback(code, state)
        return RedirectResponse(status_code=302, url=redirect_uri)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Unexpected error", exc_info=e)
    raise HTTPException(500, "Unexpected error")


# OpenAI sends an invalid token_endpoint_auth_method, so we ignore that with this
# middleware.
class OpenAIWorkaroundMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Rewrite /mcp to /mcp/ so the Starlette mount passes "/" to the sub-app
        if scope["path"] in MCP_MOUNTS:
            scope = dict(scope, path=scope["path"] + "/")

        if scope["path"] in (
            "/register",
            "/mcp/register",
            "/MCP/register",
            f"{OPENAI_MCP_PATH}/register",
            f"{CLAUDE_MCP_PATH}/register",
            f"{HERMES_MCP_PATH}/register",
        ):
            logger.info(
                "Intercepted /register request (ASGI). Attempting to modify 'token_endpoint_auth_method'."
            )

            body_chunks = []
            more_body = True
            while more_body:
                message = await receive()
                if message["type"] != "http.request":
                    logger.warning(
                        f"Unexpected ASGI message type '{message['type']}' received while reading body for /register."
                    )

                    if (
                        not body_chunks and message.get("body") is None
                    ):  # No body part in first message
                        logger.warning(
                            "No body found in first message for /register. Bypassing modification."
                        )

                        # Need to make sure the message we just consumed is passed on
                        async def pass_through_receive():
                            yield message  # The message we just consumed
                            while True:
                                yield await (
                                    receive()
                                )  # Subsequent messages from original stream

                        await self.app(scope, pass_through_receive(), send)
                        return

                body_chunks.append(message.get("body", b""))
                more_body = message.get("more_body", False)
                if message["type"] == "http.disconnect":  # Client disconnected
                    logger.warning(
                        "Client disconnected while reading body for /register."
                    )
                    return

            original_body_bytes = b"".join(body_chunks)
            new_body_bytes = original_body_bytes

            if original_body_bytes:
                try:
                    body_str = original_body_bytes.decode("utf-8")
                    data = json.loads(body_str)

                    if (
                        isinstance(data, dict)
                        and data.get("token_endpoint_auth_method")
                        == "client_secret_basic"
                    ):
                        data["token_endpoint_auth_method"] = "client_secret_post"
                        new_body_bytes = json.dumps(data).encode("utf-8")
                        # Removed the line: new_body_bytes = bytes() which was a bug
                        logger.info(
                            "Successfully modified 'token_endpoint_auth_method' to 'client_secret_post' for /register request (ASGI)."
                        )
                    else:
                        logger.info(
                            "'token_endpoint_auth_method' was not 'client_secret_basic' or key not present in /register request body (ASGI). No changes made."
                        )

                except json.JSONDecodeError:
                    logger.warning(
                        "Request body for /register was not valid JSON (ASGI). Proceeding with original body.",
                        exc_info=True,
                    )
                except UnicodeDecodeError:
                    logger.warning(
                        "Request body for /register could not be decoded as UTF-8 (ASGI). Proceeding with original body.",
                        exc_info=True,
                    )
                except Exception:
                    logger.error(
                        "An unexpected error occurred while trying to modify the request body for /register (ASGI). Proceeding with original body.",
                        exc_info=True,
                    )
            else:
                logger.info(
                    "Request body for /register is empty (ASGI). No modification attempted."
                )

            sent_synthetic_body = False

            async def new_receive_for_app():
                nonlocal sent_synthetic_body
                if not sent_synthetic_body:
                    sent_synthetic_body = True
                    return {
                        "type": "http.request",
                        "body": new_body_bytes,
                        "more_body": False,
                    }
                else:
                    return await receive()

            await self.app(scope, new_receive_for_app, send)

        else:
            await self.app(scope, receive, send)


MCP_PATHS = ("/", *MCP_RESOURCE_PATHS)


class PathFormChallengeMiddleware:
    """Point each mounted endpoint's 401 at metadata for the exact request path."""

    ROOT_DOCUMENT = '/.well-known/oauth-protected-resource"'

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in MCP_RESOURCE_PATHS:
            await self.app(scope, receive, send)
            return

        path = scope["path"]

        async def rewriting_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                challenge = headers.get("www-authenticate")
                if challenge:
                    headers["www-authenticate"] = challenge.replace(
                        self.ROOT_DOCUMENT, f'/.well-known/oauth-protected-resource{path}"')
            await send(message)

        await self.app(scope, receive, rewriting_send)


class MCPErrorLoggingMiddleware:
    """Log the body of 4xx responses on the MCP endpoint.

    The transport returns JSON-RPC errors for bad requests without logging why;
    the Cloud Run request log only shows the status. A small bounded capture
    makes "why does this client get 400s" answerable from logs.
    """

    MAX_BODY = 1024

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in MCP_PATHS:
            await self.app(scope, receive, send)
            return

        status = 0
        chunks: list[bytes] = []
        captured = 0

        async def logging_send(message):
            nonlocal status, captured
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and 400 <= status < 500:
                body = message.get("body", b"")
                if captured < self.MAX_BODY:
                    chunks.append(body[: self.MAX_BODY - captured])
                    captured += len(body)
                if not message.get("more_body", False):
                    logger.warning(
                        "mcp_http_client_error",
                        status=status,
                        method=scope.get("method"),
                        path=scope["path"],
                        body=b"".join(chunks).decode("utf-8", errors="replace"),
                    )
            await send(message)

        await self.app(scope, receive, logging_send)


app.add_middleware(OpenAIWorkaroundMiddleware)
app.add_middleware(MCPErrorLoggingMiddleware)
if not auth0_mcp.enabled():
    app.add_middleware(PathFormChallengeMiddleware)
app.add_middleware(PublicOriginMiddleware, advertised_origin=str(oauth_provider.base_url))
# Added last, so it is outermost and every line logged for a request carries
# its trace. Only JSON logs reach Cloud Logging as structured entries.
if settings.log_format == "json":
    app.add_middleware(
        TraceContextMiddleware,
        project=settings.google_cloud_project or project_from_metadata(),
    )
app.mount(OPENAI_MCP_PATH, openai_asgi_app)
app.mount(CLAUDE_MCP_PATH, claude_asgi_app)
app.mount(HERMES_MCP_PATH, hermes_asgi_app)
app.mount("/MCP", mcp_asgi_app)
app.mount("/mcp", mcp_asgi_app)
app.mount("/", mcp_asgi_app)


def main():
    if settings.fulcra_environment == "stdio":
        servers = {"standard": mcp, "openai": openai_mcp, "claude": claude_mcp}
        servers[settings.fulcra_mcp_variant].run()
    else:
        settings.state_path.mkdir(parents=True, exist_ok=True)

        uvicorn.run(
            app,
            host="0.0.0.0",
            port=settings.port,
            access_log=settings.log_format != "json",
        )


if __name__ == "__main__":
    main()
