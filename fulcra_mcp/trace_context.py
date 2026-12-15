"""Correlate log lines with the Cloud Run request (and Cloud Trace span) that
produced them.

Cloud Logging groups an entry under its request when the JSON carries
``logging.googleapis.com/trace`` as ``projects/<project>/traces/<trace-id>``.
The trace comes from the W3C ``traceparent`` header, falling back to Google's
older ``X-Cloud-Trace-Context`` header; both are set by Cloud Run's front end.

The fields are bound as structlog contextvars for the request, so every line
logged while handling it carries them, including lines logged from tool worker
threads (FastMCP copies the context into the thread).
"""

import re
import urllib.request

import structlog
from opentelemetry import trace as otel_trace

TRACE = "logging.googleapis.com/trace"
SPAN = "logging.googleapis.com/spanId"
SAMPLED = "logging.googleapis.com/trace_sampled"

# version-traceid-parentid-flags, lowercase hex; version ff is forbidden.
_TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})(?:-.*)?$")
# TRACE_ID/SPAN_ID;o=OPTIONS, the span ID in decimal; span and options optional.
_CLOUD_TRACE = re.compile(r"^([0-9a-fA-F]{32})(?:/(\d+))?(?:;o=(\d))?$")

METADATA_PROJECT_URL = "http://metadata.google.internal/computeMetadata/v1/project/project-id"


def project_from_metadata(timeout: float = 1.0) -> str | None:
    """The Google Cloud project ID from the metadata server, or ``None`` when
    not running on Google Cloud."""
    request = urllib.request.Request(METADATA_PROJECT_URL, headers={"Metadata-Flavor": "Google"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode().strip() or None
    except Exception:
        return None


def parse_trace_headers(traceparent: str | None, cloud_trace: str | None) -> dict | None:
    """``{"trace_id", "span_id", "sampled"}`` from ``traceparent``, else from
    ``X-Cloud-Trace-Context``; ``None`` if neither is usable. ``span_id`` is
    16 hex digits, as Cloud Logging expects, or ``None``."""
    if traceparent and (m := _TRACEPARENT.match(traceparent.strip())):
        version, trace_id, span_id, flags = m.groups()
        if version != "ff" and trace_id != "0" * 32 and span_id != "0" * 16:
            return {"trace_id": trace_id, "span_id": span_id, "sampled": bool(int(flags, 16) & 1)}
    if cloud_trace and (m := _CLOUD_TRACE.match(cloud_trace.strip())):
        trace_id, span, options = m.groups()
        trace_id = trace_id.lower()
        if trace_id != "0" * 32:
            span_id = None
            if span and 0 < int(span) < 2**64:
                span_id = f"{int(span):016x}"
            return {"trace_id": trace_id, "span_id": span_id, "sampled": options == "1"}
    return None


def current_span_trace() -> dict | None:
    """The active OpenTelemetry span as ``parse_trace_headers`` would give it,
    or ``None`` without one (telemetry off, or outside a request)."""
    context = otel_trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None
    return {
        "trace_id": otel_trace.format_trace_id(context.trace_id),
        "span_id": otel_trace.format_span_id(context.span_id),
        "sampled": context.trace_flags.sampled,
    }


class TraceContextMiddleware:
    """ASGI middleware binding the request's trace to every log line.

    With OpenTelemetry tracing on, FastAPI's server span (a child of the
    incoming one) is current here, so logs link to the span this server
    exports; otherwise they link to the span in the request headers."""

    def __init__(self, app, project: str | None):
        self.app = app
        self.project = project

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.project:
            await self.app(scope, receive, send)
            return
        trace = current_span_trace()
        if trace is None:
            headers = {}
            for name, value in scope.get("headers", ()):
                if name in (b"traceparent", b"x-cloud-trace-context"):
                    headers[name] = value.decode("latin-1")
            trace = parse_trace_headers(
                headers.get(b"traceparent"), headers.get(b"x-cloud-trace-context"))
        if trace is None:
            await self.app(scope, receive, send)
            return
        fields = {
            TRACE: f"projects/{self.project}/traces/{trace['trace_id']}",
            SAMPLED: trace["sampled"],
        }
        if trace["span_id"]:
            fields[SPAN] = trace["span_id"]
        with structlog.contextvars.bound_contextvars(**fields):
            await self.app(scope, receive, send)
