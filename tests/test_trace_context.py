"""Trace correlation: traceparent first, X-Cloud-Trace-Context as fallback."""

import threading

import httpx
import structlog
from structlog.testing import capture_logs

from fulcra_mcp.trace_context import (
    SAMPLED,
    SPAN,
    TRACE,
    TraceContextMiddleware,
    parse_trace_headers,
)

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"


def test_traceparent_is_parsed():
    assert parse_trace_headers(f"00-{TRACE_ID}-00f067aa0ba902b7-01", None) == {
        "trace_id": TRACE_ID, "span_id": "00f067aa0ba902b7", "sampled": True}


def test_traceparent_wins_over_cloud_trace_context():
    parsed = parse_trace_headers(f"00-{TRACE_ID}-00f067aa0ba902b7-00", "1" * 32 + "/1;o=1")
    assert parsed["trace_id"] == TRACE_ID
    assert parsed["sampled"] is False


def test_cloud_trace_context_is_the_fallback_with_its_decimal_span_as_hex():
    assert parse_trace_headers(None, f"{TRACE_ID.upper()}/12345;o=1") == {
        "trace_id": TRACE_ID, "span_id": f"{12345:016x}", "sampled": True}


def test_a_malformed_traceparent_falls_back():
    for bad in ("garbage", f"ff-{TRACE_ID}-00f067aa0ba902b7-01",
                f"00-{'0' * 32}-00f067aa0ba902b7-01", f"00-{TRACE_ID}-{'0' * 16}-01",
                f"00-{TRACE_ID.upper()}-00f067aa0ba902b7-01"):
        assert parse_trace_headers(bad, f"{TRACE_ID}/7")["span_id"] == f"{7:016x}", bad


def test_cloud_trace_context_without_span_or_options():
    assert parse_trace_headers(None, TRACE_ID) == {
        "trace_id": TRACE_ID, "span_id": None, "sampled": False}


def test_no_usable_header_gives_nothing():
    assert parse_trace_headers(None, None) is None
    assert parse_trace_headers("nope", "also/nope") is None


def _app_logging_from_a_worker_thread():
    """Logs once on the event loop and once from a thread, as tools do."""
    import anyio.to_thread

    log = structlog.get_logger("t")

    async def app(scope, receive, send):
        log.info("on_loop")
        await anyio.to_thread.run_sync(lambda: log.info("in_thread", thread=threading.get_ident()))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    return app


async def test_every_line_of_a_request_carries_its_trace_and_then_stops():
    app = TraceContextMiddleware(_app_logging_from_a_worker_thread(), project="proj")
    with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://t") as client:
            await client.get("/", headers={"traceparent": f"00-{TRACE_ID}-00f067aa0ba902b7-01"})
            await client.get("/")

    traced, untraced = logs[:2], logs[2:]
    for entry in traced:
        assert entry[TRACE] == f"projects/proj/traces/{TRACE_ID}"
        assert entry[SPAN] == "00f067aa0ba902b7"
        assert entry[SAMPLED] is True
    assert [e["event"] for e in traced] == ["on_loop", "in_thread"]
    # The next request, without a header, doesn't inherit the previous trace.
    assert len(untraced) == 2 and all(TRACE not in e for e in untraced)


async def test_without_a_project_nothing_is_bound():
    app = TraceContextMiddleware(_app_logging_from_a_worker_thread(), project=None)
    with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://t") as client:
            await client.get("/", headers={"traceparent": f"00-{TRACE_ID}-00f067aa0ba902b7-01"})
    assert logs and all(TRACE not in e for e in logs)


async def test_the_active_opentelemetry_span_wins_over_the_headers():
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider

    tracer = TracerProvider().get_tracer("t")
    app = TraceContextMiddleware(_app_logging_from_a_worker_thread(), project="proj")
    with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://t") as client:
            with tracer.start_as_current_span("server") as span:
                await client.get(
                    "/", headers={"traceparent": f"00-{TRACE_ID}-00f067aa0ba902b7-01"})
    context = span.get_span_context()
    assert logs
    for entry in logs:
        assert entry[TRACE] == f"projects/proj/traces/{trace.format_trace_id(context.trace_id)}"
        assert entry[SPAN] == trace.format_span_id(context.span_id)
        assert entry[SAMPLED] is True
