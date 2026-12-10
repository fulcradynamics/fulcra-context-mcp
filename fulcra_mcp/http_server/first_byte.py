"""Time to first byte: how long each HTTP request waits for the first byte of
actual content in its response body.

Response headers don't count: the MCP transport sends them before a tool runs
(or, on the 2026-07-28 protocol, holds them until there is something to say).
In an event stream only an event with data counts, not a keepalive ping or an
empty priming event. So for an MCP request this is the time to its first
JSON-RPC message: a progress notification or the result. For a file download
it is the time to the file's first chunk. It is the latency as the server
sees it, from the request's arrival to handing the content over to be sent;
Cloud Run's queueing, cold starts and the network are outside it.

Recorded as the ``http.server.request.time_to_first_body_byte`` histogram
(seconds), labeled with ``http.request.method``, ``http.route`` (the matched
route's template, e.g. ``/files/download/{token}``; absent when nothing
matched), ``http.response.status_code``, and for MCP requests
``mcp.method.name``, ``gen_ai.tool.name`` (tool calls) and ``error.type``
(failures). A response without a body (a 401's bare challenge, a 202, a HEAD) isn't recorded;
FastAPI's ``http.server.request.duration`` still counts those.
"""

import time
from contextvars import ContextVar

from fastmcp.server.middleware import Middleware
from fastmcp.telemetry import error_span_attributes
from opentelemetry.metrics import MeterProvider
from starlette.routing import Match, Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

METRIC = "http.server.request.time_to_first_body_byte"
# The MCP semantic conventions' boundaries for mcp.server.operation.duration.
BUCKETS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 30, 60, 120, 300)

# The MCP labels for the request being timed. The holder is set per request by
# the ASGI middleware and filled in by the FastMCP one; the handler runs in a
# copy of the request's context, so it sees (and fills) the same dict.
_labels: ContextVar[dict | None] = ContextVar("first_byte_labels", default=None)


class RequestLabels(Middleware):
    """Records an MCP request's method, tool and failure for the timing.

    The first value wins, so a call a server delegates to a mounted one keeps
    the outer labels."""

    async def on_request(self, context, call_next):
        labels = _labels.get()
        if labels is None:
            return await call_next(context)
        if context.method:
            labels.setdefault("mcp.method.name", context.method)
        try:
            return await call_next(context)
        except Exception as exc:
            labels.setdefault("error.type", error_span_attributes(exc)["error.type"])
            raise

    async def on_call_tool(self, context, call_next):
        if (labels := _labels.get()) is not None:
            labels.setdefault("gen_ai.tool.name", context.message.name)
        return await call_next(context)


def _carries_content(body: bytes, event_stream: bool) -> bool:
    """Whether a response chunk holds content, rather than nothing, an SSE
    comment (keepalive ping) or an event with empty data (priming)."""
    if not event_stream:
        return bool(body)
    return any(
        line.startswith(b"data:") and line[5:].strip()
        for line in body.splitlines()
    )


def route_template(scope: Scope) -> str | None:
    """The template of the route that served the request, under any mounts
    (e.g. ``/files/download/{token}``, ``/openai/mcp/``); ``None`` when no
    route matched, so an unmatched path never becomes a label value.

    Starlette's routing writes the innermost route it matched into the scope,
    and each mount's matched prefix into ``root_path``. Our mounts are fixed
    paths, so that prefix is too. FastAPI's router records only its own API
    routes there, so a plain Starlette route it served (the OAuth
    protected-resource documents) is looked up in the serving app's routes."""
    route = scope.get("route")
    if route is None:
        routes = getattr(getattr(scope.get("app"), "router", None), "routes", ())
        route = next(
            (r for r in routes
             if not isinstance(r, Mount) and r.matches(scope)[0] is not Match.NONE),
            None,
        )
    if route is None or isinstance(route, Mount) or not hasattr(route, "path"):
        return None
    prefix = scope.get("root_path", "").removeprefix(scope.get("app_root_path", ""))
    return prefix + route.path


class FirstByteTiming:
    """ASGI middleware timing each HTTP request to the first byte of content
    in its response body."""

    def __init__(self, app: ASGIApp, meter_provider: MeterProvider):
        self.app = app
        self.histogram = meter_provider.get_meter("fulcra_mcp").create_histogram(
            METRIC,
            unit="s",
            description="Time from a request's arrival to the first byte of content in its response body.",
            explicit_bucket_boundaries_advisory=BUCKETS,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        labels: dict = {}
        status = 0
        event_stream = False
        recorded = False

        async def timing_send(message: Message) -> None:
            nonlocal status, event_stream, recorded
            if not recorded:
                if message["type"] == "http.response.start":
                    status = message["status"]
                    content_type = dict(message.get("headers", ())).get(b"content-type", b"")
                    event_stream = content_type.startswith(b"text/event-stream")
                elif message["type"] == "http.response.body" and _carries_content(
                    message.get("body", b""), event_stream
                ):
                    recorded = True
                    attributes = {
                        "http.request.method": scope["method"],
                        "http.response.status_code": status,
                        **labels,
                    }
                    if route := route_template(scope):
                        attributes["http.route"] = route
                    self.histogram.record(time.perf_counter() - start, attributes)
            await send(message)

        token = _labels.set(labels)
        try:
            await self.app(scope, receive, timing_send)
        finally:
            _labels.reset(token)
