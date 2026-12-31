"""Moving whole files, including large and binary ones, between Fulcra and the
client, without passing their bytes through the model.

* **Resources.** ``fulcra://files/{path}`` (and, for files another user shares,
  ``fulcra://users/{fulcra_userid}/files/{path}``) serve a file's bytes through
  ``resources/read``.
* **The file manager panel** (an MCP App, ``ui://fulcra/file-manager/v4.html``).
  In hosts that display MCP Apps, ``open_file_manager`` shows a panel where the
  user browses folders, drops files in to upload them and downloads files. The
  panel uploads in chunks through two app-only tools, ``start_file_upload`` and
  ``upload_file_chunk``, which feed a resumable upload to Fulcra's storage. It
  downloads through ``resources/read`` and the host's ``ui/download-file``, or a
  download link where the host can't do that.
* **Download links** (``read_file(as_link=True)``), for any client: a short-lived
  link the user opens in a browser. ``main.py`` serves ``/files/download/<token>``.

Clients without MCP Apps still list the app-only tools (the protocol doesn't let
a server vary its tool list by client), so their descriptions say what to use
instead.
"""

import asyncio
import base64
import binascii
import functools
import hashlib
import http.cookiejar
import inspect
import json
import mimetypes
import secrets
import time
import urllib.parse
import weakref
from pathlib import Path, PurePosixPath

try:
    import fcntl
except ImportError:  # Windows, where only the local stdio server runs
    fcntl = None

import anyio
import anyio.to_thread
import httpx
import structlog
from fastmcp.apps.config import AppConfig, ResourceCSP
from fastmcp.exceptions import ResourceError, ToolError
from fastmcp.resources import ResourceContent
from fastmcp.utilities.mime import UI_MIME_TYPE
from fulcra_api.exceptions import FulcraAPIError, FulcraRequestError, FulcraTimeoutError

from . import tools, ui_versions
from .credentials import request_grant_id
from .file_manager_ui import FILE_MANAGER_BUNDLES, FILE_MANAGER_HTML, FILE_MANAGER_VERSION
from .settings import settings
from .tools import _file_path, _friendly_http_errors, _slim_file, tools_mcp
from .user_agent import user_agent

logger = structlog.getLogger(__name__)

def file_manager_uri(version: int) -> str:
    return f"ui://fulcra/file-manager/v{version}.html"


FILE_MANAGER_URI = file_manager_uri(FILE_MANAGER_VERSION)

# Resumable uploads take chunks in multiples of 256 KiB, except the last.
UPLOAD_GRANULE = 256 * 1024
UPLOAD_CHUNK_BYTES = 8 * UPLOAD_GRANULE  # 2 MiB: what the panel sends
MAX_UPLOAD_CHUNK_BYTES = 32 * UPLOAD_GRANULE  # 8 MiB: the most one call takes
MAX_UPLOAD_BYTES = 2 * 1024**3
UPLOAD_TTL_SECONDS = 24 * 3600

# resources/read carries the whole file, base64-encoded, in one message.
MAX_RESOURCE_BYTES = 20 * 1024**2

DOWNLOAD_LINK_TTL_SECONDS = 600

# write_file's base64 mode: the model writes every character of it.
MAX_WRITE_BASE64_BYTES = 5 * 1024**2

# For agents in clients that can't show the panel.
WITHOUT_THE_PANEL = (
    "If this client can't display the file manager panel: write_file uploads "
    "text, or base64 with encoding='base64' (up to 5 MB); for a file on disk, "
    "encoding='upload_link' returns a link to send it to with curl (up to 30 MB). "
    "Otherwise use start_file_upload and upload_file_chunk, or the Fulcra CLI "
    "(`uvx fulcra-api file upload`). read_file reads a file's contents, including "
    "spreadsheets as CSV, and with as_link=true gives the user a link to download "
    "any file."
)


def file_resource_uri(path: str, fulcra_userid: str | None = None) -> str:
    """The resource URI for a file path, e.g. ``fulcra://files/docs/a%20b.xlsx``."""
    quoted = urllib.parse.quote(path.lstrip("/"))
    if fulcra_userid:
        return f"fulcra://users/{fulcra_userid}/files/{quoted}"
    return f"fulcra://files/{quoted}"


def guess_content_type(name: str, default: str = "application/octet-stream") -> str:
    return mimetypes.guess_type(name)[0] or default


SPREADSHEET_SUFFIXES = (".xlsx", ".xlsm")

# A spreadsheet is a zip file, so read_file has to fetch all of it.
MAX_SPREADSHEET_FILE_BYTES = 20 * 1024**2
# Bounds on converting one: the cells read cost time even when they're empty,
# and a few kilobytes of workbook can span Excel's whole grid.
MAX_SPREADSHEET_COLUMNS = 200
MAX_SPREADSHEET_CELLS = 1_000_000


def is_spreadsheet(path: str) -> bool:
    return path.lower().endswith(SPREADSHEET_SUFFIXES)


def spreadsheet_as_csv(data: bytes, max_chars: int) -> str | None:
    """An Excel workbook as CSV text, one section per sheet; ``None`` if ``data``
    isn't one. Cells hold their last computed values, not formulas.

    Bounded however large the workbook says it is: it stops after ``max_chars``
    characters or ``MAX_SPREADSHEET_CELLS`` cells read, and reads at most
    ``MAX_SPREADSHEET_COLUMNS`` columns. Empty rows and trailing empty cells are
    left out. When it stops early, the last line says why.
    """
    import csv
    import io

    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        return None
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    cells_left = MAX_SPREADSHEET_CELLS
    stopped = None
    try:
        for sheet in workbook.worksheets:
            out.write(f"# Sheet: {sheet.title}\n")
            columns = min(sheet.max_column or MAX_SPREADSHEET_COLUMNS, MAX_SPREADSHEET_COLUMNS)
            if (sheet.max_column or 0) > MAX_SPREADSHEET_COLUMNS:
                out.write(f"# (only the first {MAX_SPREADSHEET_COLUMNS} columns)\n")
            for row in sheet.iter_rows(max_col=columns, values_only=True):
                cells_left -= len(row)
                values = list(row)
                while values and values[-1] is None:
                    values.pop()
                if values:
                    writer.writerow(["" if v is None else v for v in values])
                if out.tell() > max_chars:
                    stopped = "the text limit"
                    break
                if cells_left <= 0:
                    stopped = f"{MAX_SPREADSHEET_CELLS} cells"
                    break
            if stopped:
                break
            out.write("\n")
    finally:
        workbook.close()
    text = out.getvalue()[:max_chars]
    if stopped:
        text += f"\n# (stopped after {stopped}; the rest of the workbook isn't shown)\n"
    return text


# ---------------------------------------------------------------- state store


def _record_path(kind: str, key: str) -> Path:
    """Where a record lives under the server's state directory. ``key`` may be a
    secret, so the filename is its hash."""
    digest = hashlib.sha256(key.encode()).hexdigest()
    return settings.state_path / kind / f"{digest}.json"


def _save_record(kind: str, key: str, record: dict) -> None:
    path = _record_path(kind, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))


def _load_record(kind: str, key: str) -> dict | None:
    """The record, or ``None`` if it's missing or has expired."""
    path = _record_path(kind, key)
    try:
        record = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None
    if record.get("expires_at", 0) < time.time():
        path.unlink(missing_ok=True)
        return None
    return record


def _delete_record(kind: str, key: str) -> None:
    _record_path(kind, key).unlink(missing_ok=True)


class RecordChanged(Exception):
    """Another process wrote a record between our reading and writing it."""


def _change_record(kind: str, key: str, change) -> dict | None:
    """Change a record in one step that no other server process can interleave
    with. ``change(record)`` returns the record to write, or ``None`` to leave
    it as it is.

    Returns the record as it now stands, or ``None`` if it's missing or has
    expired. Raises ``RecordChanged``, having written nothing, if another
    process wrote the record first.

    On Cloud Run the state directory is a GCS bucket mounted with gcsfuse, which
    has no locks, so there (``settings.state_bucket``) the record is read and
    written through the GCS API, the write conditioned on the generation read.
    Elsewhere a file lock does the job.
    """
    if settings.state_bucket:
        return _change_bucket_record(kind, key, change)
    return _change_local_record(kind, key, change)


def _change_local_record(kind: str, key: str, change) -> dict | None:
    try:
        f = _record_path(kind, key).open("r+")
    except FileNotFoundError:
        return None
    with f:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX)
        try:
            record = json.loads(f.read())
        except ValueError:
            return None
        if record.get("expires_at", 0) < time.time():
            return None
        new = change(record)
        if new is None:
            return record
        f.seek(0)
        f.truncate()
        f.write(json.dumps(new))
        return new


@functools.cache
def _state_bucket():
    from google.cloud import storage

    return storage.Client().bucket(settings.state_bucket)


def _change_bucket_record(kind: str, key: str, change) -> dict | None:
    from google.api_core.exceptions import NotFound, PreconditionFailed

    # The mount maps the bucket's root to state_path.
    name = _record_path(kind, key).relative_to(settings.state_path).as_posix()
    blob = _state_bucket().get_blob(name)
    if blob is None:
        return None
    generation = blob.generation
    try:
        record = json.loads(blob.download_as_bytes(if_generation_match=generation))
        if record.get("expires_at", 0) < time.time():
            return None
        new = change(record)
        if new is None:
            return record
        try:
            blob.upload_from_string(
                json.dumps(new), content_type="application/json", if_generation_match=generation
            )
        except PreconditionFailed:
            # The client retries this write after a timeout or 5xx. If an
            # earlier attempt landed, the retry fails its precondition on our
            # own write: the record holding exactly `new` means it succeeded.
            if _read_bucket_record(name) == new:
                return new
            raise
        return new
    except PreconditionFailed as e:
        raise RecordChanged(f"{kind} record changed while being updated") from e
    except (NotFound, ValueError):
        return None


def _read_bucket_record(name: str) -> dict | None:
    from google.api_core.exceptions import NotFound

    blob = _state_bucket().get_blob(name)
    try:
        return json.loads(blob.download_as_bytes(if_generation_match=blob.generation)) if blob else None
    except (NotFound, ValueError):
        return None


# ------------------------------------------------------------------ resources


async def _read_file(path: str, fulcra_userid: str | None) -> list[ResourceContent]:
    fulcra = await tools.get_async_fulcra_object()
    # The file manager panel builds this URI with the owner its tool was given,
    # which can be a handle.
    try:
        fulcra_userid = await tools._user_id(fulcra, fulcra_userid)
    except tools._UnknownUser as e:
        raise ResourceError(str(e)) from None
    # FastMCP has already percent-decoded the template's path.
    path = _file_path(path)
    try:
        record = (await fulcra.files.resolve(path, fulcra_userid=fulcra_userid))[0]
    except Exception:
        if fulcra_userid:
            raise ResourceError(
                f"User {fulcra_userid} doesn't share a file at {path!r} with this user."
            )
        raise ResourceError(f"No file at {path!r}. list_files shows what's there.")
    too_large = (
        f"too large to read in one message (the most is {MAX_RESOURCE_BYTES}). "
        "read_file with as_link=true gives a link to it."
    )
    size = record.get("size") or 0
    if size > MAX_RESOURCE_BYTES:
        raise ResourceError(f"{path} is {size} bytes, {too_large}")
    # The record's size can be missing or stale: read no more than the limit.
    async with await fulcra.files.download(record["id"], fulcra_userid=fulcra_userid) as f:
        data = await f.aread(MAX_RESOURCE_BYTES + 1)
    if len(data) > MAX_RESOURCE_BYTES:
        raise ResourceError(f"{path} is {too_large}")
    mime_type = guess_content_type(record.get("name") or path)
    if _is_text_type(mime_type):
        try:
            return [ResourceContent(data.decode("utf-8"), mime_type=mime_type)]
        except UnicodeDecodeError:
            pass
    return [ResourceContent(data, mime_type=mime_type)]


def _is_text_type(mime_type: str) -> bool:
    return mime_type.startswith("text/") or mime_type in (
        "application/json",
        "application/xml",
        "application/javascript",
        "application/x-yaml",
    )


@tools_mcp.resource(
    "fulcra://files/{path*}",
    name="Fulcra file",
    description="A file in the user's Fulcra account, by its path.",
)
async def file_resource(path: str) -> list[ResourceContent]:
    return await _read_file(path, None)


@tools_mcp.resource(
    "fulcra://users/{fulcra_userid}/files/{path*}",
    name="Shared Fulcra file",
    description="A file another Fulcra user shares with this user.",
)
async def shared_file_resource(fulcra_userid: str, path: str) -> list[ResourceContent]:
    return await _read_file(path, fulcra_userid)


FILE_MANAGER_PANEL = dict(
    mime_type=UI_MIME_TYPE,
    app=AppConfig(
        prefers_border=True,
        # Rubik, Fulcra's typeface, from Google Fonts. Hosts that refuse these
        # fall back to the system font.
        csp=ResourceCSP(
            resource_domains=["https://fonts.googleapis.com", "https://fonts.gstatic.com"]
        ),
    ),
)


@tools_mcp.resource(
    FILE_MANAGER_URI,
    name="Fulcra file manager",
    description="The panel open_file_manager shows.",
    **FILE_MANAGER_PANEL,
)
def file_manager_ui() -> str:
    return FILE_MANAGER_HTML


def keep_earlier_file_managers(server=tools_mcp, bundles=FILE_MANAGER_BUNDLES) -> None:
    """Serve earlier panels at the URIs they shipped under, with the current CSP."""
    for version, bundle in sorted(bundles.items()):
        if version != FILE_MANAGER_VERSION:
            ui_versions.keep_readable(
                server, file_manager_uri(version),
                lambda bundle=bundle: bundle.read_text(encoding="utf-8"), **FILE_MANAGER_PANEL)


keep_earlier_file_managers()
tools_mcp.add_middleware(ui_versions.CurrentVersionsOnly())


# ----------------------------------------------------------- the file manager


def _raising_http_errors(func):
    """Like ``_friendly_http_errors``, but for tools that return structured
    results: the friendly message is raised as a tool error, not returned."""
    friendly = _friendly_http_errors(func)

    if inspect.iscoroutinefunction(func):
        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            result = await friendly(*args, **kwargs)
            if isinstance(result, str):
                raise ToolError(result)
            return result

        return async_wrapper

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        result = friendly(*args, **kwargs)
        if isinstance(result, str):
            raise ToolError(result)
        return result

    return wrapper



@tools_mcp.tool(
    annotations={"title": "Open File Manager", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    app=AppConfig(resource_uri=FILE_MANAGER_URI),
)
@_friendly_http_errors
async def open_file_manager(path: str = "/", fulcra_userid: str | None = None) -> str:
    """Show the user a file manager for their Fulcra files, where they can
    upload files from their computer (any type or size, such as spreadsheets)
    and download files. Use it when the user wants to upload or download files.

    Args:
        path: The folder or exact file to open (default "/").
        fulcra_userid: Optional file owner, by ID or handle. Shared files open read-only;
            access still requires a separate file share.
    """
    fulcra = await tools.get_async_fulcra_object()
    fulcra_userid = await tools._user_id(fulcra, fulcra_userid)
    path = _file_path(path)
    result = await tools._list_file_entries(fulcra, path, fulcra_userid)
    if isinstance(result, str):
        return result
    if fulcra_userid:
        return (
            f"Showing read-only Fulcra files owned by {fulcra_userid} at {path}. "
            "If the panel is unavailable, use list_files or read_file(as_link=true) "
            f"with this exact fulcra_userid. Files: {json.dumps(result)}"
        )
    return (
        f"Showing the Fulcra file manager at {path}. Files the user uploads "
        "there appear in list_files. "
        + WITHOUT_THE_PANEL
        + f" Files at {path}: "
        + json.dumps(result)
    )


@tools_mcp.prompt(
    name="files",
    title="Fulcra files",
    description="Open the Fulcra file manager to upload or download files.",
)
def files_prompt(path: str = "/") -> str:
    """A slash command (an MCP prompt) for the file manager. Prompts cost no
    model context until the user picks one, unlike tools.

    Args:
        path: The folder to open (default "/").
    """
    return (
        f"Open my Fulcra file manager at {_file_path(path)} with open_file_manager, "
        "so I can upload or download files."
    )


NO_ACCOUNT = "This session isn't connected to a Fulcra account."


@tools_mcp.tool(
    annotations={"title": "Start File Upload", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    app=AppConfig(resource_uri=FILE_MANAGER_URI, visibility=["app"]),
    # The panel calls this; the model never should (it would have to write out
    # each 256 KiB chunk as base64), so the description stays a single line.
    description="Starts an upload from the file manager panel.",
)
@_raising_http_errors
async def start_file_upload(
    path: str, size: int, content_type: str | None = None
) -> dict:
    """Start uploading a file of any type or size, in chunks, for the file
    manager panel, which then sends the bytes in order with upload_file_chunk.

    An existing file at `path` gets a new version. Returns the upload_id, and
    the chunk size to use: every chunk but the last must be a multiple of
    256 KiB. The Args below are kept to a few words, since they end up in the
    tool's input schema.

    Args:
        path: Full path to write to.
        size: File size in bytes.
        content_type: MIME type; guessed if omitted.
    """
    grant_id = await request_grant_id()
    if grant_id is None:
        raise ToolError(NO_ACCOUNT)
    path = _file_path(path)
    name = PurePosixPath(path).name
    if not name:
        raise ToolError("path must end in a file name, e.g. /reports/q3.xlsx.")
    if size < 0 or size > MAX_UPLOAD_BYTES:
        raise ToolError(f"size must be between 0 and {MAX_UPLOAD_BYTES} bytes.")
    content_type = content_type or guess_content_type(name)

    response = await _create_upload_session(
        await tools.get_async_fulcra_object(), path, size, content_type
    )
    upload_id = secrets.token_urlsafe(16)
    await anyio.to_thread.run_sync(
        _save_record,
        "uploads",
        upload_id,
        {
            "grant_id": grant_id,
            "url": response["url"],
            "path": path,
            "size": size,
            "received": 0,
            "file": _new_file_summary(response.get("file")),
            "expires_at": time.time() + UPLOAD_TTL_SECONDS,
        },
    )
    logger.info("file_upload_started", path=path, size=size)
    return {
        "upload_id": upload_id,
        "path": path,
        "size": size,
        "chunk_size": UPLOAD_CHUNK_BYTES,
    }


def _new_file_summary(file: dict) -> dict:
    """A just-uploaded file's record, minus its state: that was captured when the
    upload began, and Fulcra marks the file uploaded a moment after the last
    byte arrives."""
    return {k: v for k, v in _slim_file(file or {}).items() if k != "state"}


async def _create_upload_session(fulcra, path: str, size: int, content_type: str) -> dict:
    """Start a resumable upload of ``size`` bytes to ``path``. Returns Fulcra's
    response: the upload ``url`` and the new ``file`` record."""
    return json.loads(
        await fulcra.fulcra_api(
            "/input/v1/file_upload",
            method="POST",
            data={
                "content_length": size,
                "content_type": content_type,
                "name": PurePosixPath(path).name,
                "path": str(PurePosixPath(path).parent),
            },
        )
    )


# ------------------------------------------------------------ storage uploads
#
# A file's bytes go to the resumable-upload URL Fulcra hands out for it, one
# range at a time. fulcra-api can only send a whole file in one request, so
# this is done here, with httpx. The URL is presigned: no Fulcra credentials.

STORAGE_TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests replace the network

# One client per event loop: a connection pool belongs to the loop it was
# opened on (the hosted server has one loop; some tests run several).
_storage_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = (
    weakref.WeakKeyDictionary()
)


def _storage_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _storage_clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            transport=STORAGE_TRANSPORT,
            timeout=httpx.Timeout(settings.http_timeout_seconds),
            # Shared by every user's uploads: never keep a cookie.
            cookies=http.cookiejar.CookieJar(http.cookiejar.DefaultCookiePolicy(allowed_domains=[])),
            headers={"User-Agent": user_agent()},
        )
        _storage_clients[loop] = client
    return client


async def close_storage_client() -> None:
    """Close this event loop's storage client, if it has one (at shutdown)."""
    client = _storage_clients.pop(asyncio.get_running_loop(), None)
    if client is not None:
        await client.aclose()


async def _put_chunk(url: str, data: bytes, start: int, total: int) -> int:
    """Send one chunk of a resumable upload. Returns how many bytes storage has
    now committed; ``total`` once the upload is complete.

    Raises ``FulcraAPIError`` for a refusal and ``FulcraRequestError`` when
    storage can't be reached, as fulcra-api does, so callers handle both alike.
    Neither carries the URL in its message: the URL is the upload's credential."""
    if data:
        content_range = f"bytes {start}-{start + len(data) - 1}/{total}"
    else:
        content_range = f"bytes */{total}"
    try:
        response = await _storage_client().put(url, content=data, headers={"Content-Range": content_range})
    except httpx.TimeoutException as e:
        raise FulcraTimeoutError("Storage did not respond in time.", method="PUT") from e
    except httpx.RequestError as e:
        raise FulcraRequestError(f"Storage could not be reached ({type(e).__name__}).", method="PUT") from e
    if response.status_code == 308:
        # 308 Resume Incomplete: Range says what storage has so far.
        committed = response.headers.get("Range")
        return int(committed.rsplit("-", 1)[1]) + 1 if committed else 0
    if not response.is_success:
        raise FulcraAPIError(
            response.status_code, response.reason_phrase, body=response.content[:2000], method="PUT"
        )
    return total


@tools_mcp.tool(
    annotations={"title": "Upload File Chunk", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    app=AppConfig(resource_uri=FILE_MANAGER_URI, visibility=["app"]),
    # The panel calls this; the model never should (it would have to write out
    # each 256 KiB chunk as base64), so the description stays a single line.
    description="Sends one chunk of an upload from the file manager panel.",
)
@_raising_http_errors
async def upload_file_chunk(upload_id: str, offset: int, data: str) -> dict:
    """Send the next chunk of an upload begun with start_file_upload, for the
    file manager panel.

    Chunks go in order, and resending one that already arrived is harmless.
    Every chunk but the last must be a multiple of 256 KiB, and at most 8 MiB.
    Returns how many bytes have arrived, and the file once the last chunk is
    in. The Args are kept short, as in start_file_upload.

    Args:
        upload_id: From start_file_upload.
        offset: Chunk start, in bytes.
        data: The chunk, base64.
    """
    grant_id = await request_grant_id()
    if grant_id is None:
        raise ToolError(NO_ACCOUNT)
    record = await anyio.to_thread.run_sync(_load_record, "uploads", upload_id)
    if record is None or record["grant_id"] != grant_id:
        raise ToolError(
            f"No upload {upload_id!r} in progress; it may have expired. Start "
            "again with start_file_upload."
        )
    if record.get("done"):
        # Already complete: the caller missed the reply to the last chunk.
        # Answer it again rather than letting a retry start a second upload.
        return record["result"]
    try:
        chunk = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ToolError("data must be base64.")

    size, received = record["size"], record["received"]
    end = offset + len(chunk)
    if offset < received and end <= received:
        return {"upload_id": upload_id, "received": received, "size": size, "done": False}
    if offset != received:
        raise ToolError(f"Expected the chunk starting at byte {received}, got {offset}.")
    if end > size:
        raise ToolError(f"The chunk ends at byte {end}, past the file's size ({size}).")
    if len(chunk) > MAX_UPLOAD_CHUNK_BYTES:
        raise ToolError(f"A chunk can be at most {MAX_UPLOAD_CHUNK_BYTES} bytes.")
    if end < size and len(chunk) % UPLOAD_GRANULE:
        raise ToolError(
            f"Every chunk but the last must be a multiple of {UPLOAD_GRANULE} bytes."
        )
    if not chunk and size:
        raise ToolError("The chunk is empty.")

    committed = await _put_chunk(record["url"], chunk, offset, size)
    if committed >= size:
        result = {
            "upload_id": upload_id,
            "received": size,
            "size": size,
            "done": True,
            "path": record["path"],
            "file": record["file"],
            "resource_uri": file_resource_uri(record["path"]),
        }
        # Kept until the record expires, so a resent last chunk gets this
        # answer again instead of an unknown upload.
        record.update(received=size, done=True, result=result)
        await anyio.to_thread.run_sync(_save_record, "uploads", upload_id, record)
        logger.info("file_upload_finished", path=record["path"], size=size)
        return result
    record["received"] = committed
    await anyio.to_thread.run_sync(_save_record, "uploads", upload_id, record)
    return {"upload_id": upload_id, "received": committed, "size": size, "done": False}


# ------------------------------------------------------------ download links


def _unique_local_path(folder: Path, name: str) -> Path:
    candidate = folder / name
    stem, suffix = Path(name).stem, Path(name).suffix
    counter = 1
    while candidate.exists():
        candidate = folder / f"{stem} ({counter}){suffix}"
        counter += 1
    return candidate


async def download_link_for(fulcra, record: dict, path: str, fulcra_userid: str | None) -> dict:
    """A way for the user to download a file: a link that works for 10 minutes,
    or, from a server running on the user's computer, the file saved there.
    Used by read_file(as_link=True) and the file manager."""
    name = record.get("name") or PurePosixPath(path).name

    if settings.fulcra_environment == "stdio":
        # This server runs on the user's computer: save the file there.
        folder = Path.home() / "Downloads"
        folder.mkdir(parents=True, exist_ok=True)
        target = _unique_local_path(folder, name)
        async with (
            await fulcra.files.download(record["id"], fulcra_userid=fulcra_userid) as f,
            await anyio.open_file(target, "wb") as out,
        ):
            async for chunk in f.aiter_bytes():
                await out.write(chunk)
        return {
            "saved_to": str(target),
            "name": name,
            "size": record.get("size"),
            "note": "This server runs on the user's computer, so the file was saved there.",
        }

    grant_id = await request_grant_id()
    if grant_id is None:
        raise ToolError(NO_ACCOUNT)
    token = secrets.token_urlsafe(32)
    expires_at = time.time() + DOWNLOAD_LINK_TTL_SECONDS
    await anyio.to_thread.run_sync(
        _save_record,
        "download_links",
        token,
        {
            "grant_id": grant_id,
            "file_id": record["id"],
            "fulcra_userid": fulcra_userid,
            "name": name,
            "expires_at": expires_at,
        },
    )
    url = f"{settings.public_origin}/files/download/{token}"
    return {
        "url": url,
        "name": name,
        "size": record.get("size"),
        "expires_in_seconds": DOWNLOAD_LINK_TTL_SECONDS,
        "note": "Give the user this link to open in a browser. It works for 10 minutes.",
    }


# -------------------------------------------------------------- upload links

UPLOAD_LINK_TTL_SECONDS = 600
# One link upload is one HTTP request, and Cloud Run caps an HTTP/1 request body
# at 32 MiB. Larger files go through the file manager, which sends chunks.
MAX_LINK_UPLOAD_BYTES = 30 * 1024**2
LINK_UPLOAD_CHUNK_BYTES = 32 * UPLOAD_GRANULE  # 8 MiB
# A link upload in progress longer than this is taken to have died.
LINK_UPLOAD_STALE_SECONDS = 300


def make_upload_link(path: str, grant_id: str) -> str:
    """A short-lived URL that saves one file, sent in a PUT, to ``path``."""
    token = secrets.token_urlsafe(32)
    _save_record(
        "upload_links",
        token,
        {
            "grant_id": grant_id,
            "path": path,
            "state": "new",
            "expires_at": time.time() + UPLOAD_LINK_TTL_SECONDS,
        },
    )
    return f"{settings.public_origin}/files/upload/{token}"


LINK_EXPIRED = "This upload link has expired. Ask for a new one."
LINK_BUSY = "An upload to this link is already in progress."


def _link_upload_running(record: dict) -> bool:
    return (
        record["state"] == "uploading"
        and time.time() - record["started_at"] < LINK_UPLOAD_STALE_SECONDS
    )


class LinkUploadError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


async def _send_link_chunk(url: str, pending: bytearray, count: int, sent: int, total: int) -> int:
    """Send the first ``count`` bytes of ``pending``, which starts at byte
    ``sent``. Drops from ``pending`` only what storage confirms, and returns the
    new confirmed offset."""
    committed = await _put_chunk(url, bytes(pending[:count]), sent, total)
    if committed >= total:
        pending.clear()
        return total
    progress = committed - sent
    if progress <= 0 or progress > count:
        # No progress, or storage reports bytes it was never sent, or forgot
        # some it had confirmed (already dropped here): start again.
        raise LinkUploadError(502, "Storage didn't take the file. Try again.")
    del pending[:progress]
    return committed


async def receive_link_upload(token: str, length: int | None, body, fulcra_for) -> dict:
    """Save the file PUT to an upload link. ``body`` yields the request's bytes;
    ``await fulcra_for(grant_id)`` gives the client to act as.

    A link saves one file. Once it has, sending to it again returns the same
    result without storing anything, so a retry after a lost reply is safe.
    Raises ``LinkUploadError`` with the HTTP status and a message for the sender.
    """
    record = await anyio.to_thread.run_sync(_load_record, "upload_links", token)
    if record is None:
        raise LinkUploadError(410, LINK_EXPIRED)
    if record["state"] == "done":
        return record["result"]
    if _link_upload_running(record):
        raise LinkUploadError(409, LINK_BUSY)
    if length is None:
        raise LinkUploadError(411, "Send the file with its length, e.g. curl -T <file> <link>.")
    if length > MAX_LINK_UPLOAD_BYTES:
        raise LinkUploadError(
            413,
            f"An upload link takes at most {MAX_LINK_UPLOAD_BYTES} bytes; this file is "
            f"{length}. Upload it with open_file_manager instead.",
        )

    # Claim the link. Two requests can both get this far; only one claim lands.
    claim = secrets.token_hex(8)

    def take(current: dict) -> dict | None:
        if current["state"] == "done" or _link_upload_running(current):
            return None
        return dict(current, state="uploading", started_at=time.time(), claim=claim)

    try:
        record = await anyio.to_thread.run_sync(_change_record, "upload_links", token, take)
    except RecordChanged:
        raise LinkUploadError(409, LINK_BUSY) from None
    if record is None:
        raise LinkUploadError(410, LINK_EXPIRED)
    if record["state"] == "done":
        return record["result"]
    if record.get("claim") != claim:
        raise LinkUploadError(409, LINK_BUSY)
    try:
        path = record["path"]
        fulcra = await fulcra_for(record["grant_id"])
        session = await _create_upload_session(fulcra, path, length, guess_content_type(path))
        # `sent` is what storage has confirmed; `pending` holds every byte after
        # it. Storage may confirm only part of a chunk, and the rest is resent.
        url, sent, pending = session["url"], 0, bytearray()
        async for piece in body:
            pending += piece
            if sent + len(pending) > length:
                raise LinkUploadError(400, "The upload sent more bytes than its Content-Length.")
            while len(pending) >= LINK_UPLOAD_CHUNK_BYTES and sent + len(pending) < length:
                sent = await _send_link_chunk(url, pending, LINK_UPLOAD_CHUNK_BYTES, sent, length)
        if sent + len(pending) != length:
            raise LinkUploadError(400, "The upload ended before its Content-Length.")
        sent = await _send_link_chunk(url, pending, len(pending), sent, length)
        while sent < length:
            sent = await _send_link_chunk(url, pending, len(pending), sent, length)
    except BaseException:
        # Let the sender try again with the same link.
        record.update(state="new")
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(_save_record, "upload_links", token, record)
        raise

    result = {
        "path": path,
        "size": length,
        "file": _new_file_summary(session.get("file")),
        "resource_uri": file_resource_uri(path),
    }
    record.update(state="done", result=result)
    await anyio.to_thread.run_sync(_save_record, "upload_links", token, record)
    logger.info("file_link_upload_finished", path=path, size=length)
    return result


def download_link_target(token: str) -> dict | None:
    """The download a link's token stands for, or ``None`` if it's unknown or
    has expired. Used by the ``/files/download/<token>`` route."""
    return _load_record("download_links", token)
