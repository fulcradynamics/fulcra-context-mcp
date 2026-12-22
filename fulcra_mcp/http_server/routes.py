"""HTTP routes served beside the MCP mounts: ownership checks, listing metadata and file links."""

import hashlib
import json
import urllib.parse
from pathlib import Path

import anyio
import anyio.to_thread
import structlog
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

from .. import file_transfer, server_info
from ..credentials import fulcra_for_grant
from ..settings import settings

logger = structlog.getLogger(__name__)

STATIC_DIR = Path(__file__).parent.parent / "static"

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

router = APIRouter()

# Glama's directory verifies ownership of the hosted server by fetching this
# file. It is a single explicit route rather than a StaticFiles mount because
# the fastmcp app mounted at "/" serves the OAuth discovery documents under the
# same /.well-known prefix, and a mount there would shadow them.
@router.get("/.well-known/glama.json", include_in_schema=False)
async def glama_manifest() -> Response:
    return FileResponse(
        STATIC_DIR / ".well-known" / "glama.json", media_type="application/json"
    )


# Public token the OpenAI plugin portal checks to verify ownership of this
# domain. Each deployment sets its own via OPENAI_APPS_CHALLENGE.
@router.get("/.well-known/openai-apps-challenge", include_in_schema=False)
async def openai_apps_challenge() -> Response:
    if not settings.openai_apps_challenge:
        raise HTTPException(status_code=404)
    return Response(settings.openai_apps_challenge, media_type="text/plain")


# Listing icon for the MCP registry and connector directories (server.json
# points here). Self-hosted so the URL is stable; the marketing site's assets
# live on a hashed Webflow CDN path that changes whenever the image is replaced.
@router.get("/icon.png", include_in_schema=False)
async def icon() -> Response:
    return FileResponse(STATIC_DIR / "icon.png", media_type="image/png")


def _server_card_response() -> tuple[bytes, str]:
    body = json.dumps(server_info.server_card(), indent=2).encode()
    return body, '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


@router.get("/mcp/server-card", include_in_schema=False)
async def server_card(request: Request) -> Response:
    body, etag = _server_card_response()
    headers = {**SERVER_CARD_HEADERS, "ETag": etag}
    sent = {t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")}
    if etag in sent or "*" in sent:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type=server_info.SERVER_CARD_MEDIA_TYPE, headers=headers)


@router.options("/mcp/server-card", include_in_schema=False)
async def server_card_preflight() -> Response:
    return Response(status_code=204, headers=SERVER_CARD_HEADERS)


@router.get("/files/download/{token}")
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
    fulcra = fulcra_for_grant(target["grant_id"])
    if fulcra is None:
        return Response(
            "The Fulcra sign-in behind this link has ended. Reconnect Fulcra and ask for a new link.",
            status_code=410,
            media_type="text/plain",
        )
    try:
        upstream = fulcra.files.download(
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
    return _UpstreamFileResponse(
        upstream,
        media_type=file_transfer.guess_content_type(name),
        headers=headers,
    )


DOWNLOAD_CHUNK_BYTES = 256 * 1024


class _UpstreamFileResponse(StreamingResponse):
    """Streams a Fulcra download, and closes it however the response ends.

    The download holds its connection until it's closed or read to the end.
    If the browser goes away partway, Starlette neither closes the body
    iterator nor runs a background task, so the close is done here."""

    def __init__(self, upstream, **kwargs):
        super().__init__(iter(lambda: upstream.read(DOWNLOAD_CHUNK_BYTES), b""), **kwargs)
        self.upstream = upstream

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Shielded: on a disconnect this runs while being cancelled.
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self.upstream.close)


@router.put("/files/upload/{token}")
async def file_upload(token: str, request: Request) -> Response:
    """Receive a file sent to a link made by write_file(encoding="upload_link"),
    e.g. with `curl -T report.xlsx <link>`. The link is the only credential, so
    it's short-lived; it acts for the login that made it."""

    def fulcra_for(grant_id: str):
        fulcra = fulcra_for_grant(grant_id)
        if fulcra is None:
            raise file_transfer.LinkUploadError(
                410, "The Fulcra sign-in behind this link has ended. Reconnect Fulcra and ask for a new link."
            )
        return fulcra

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
