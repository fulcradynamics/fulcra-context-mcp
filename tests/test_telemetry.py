"""OpenTelemetry export: off without an endpoint, Google-authenticated for
googleapis.com, plain otherwise; FastAPI's spans reach the exporter."""

import io

import httpx
import pytest
from google.auth.credentials import AnonymousCredentials
from google.auth.transport.requests import AuthorizedSession
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http import metric_exporter, trace_exporter
from opentelemetry.resourcedetector.gcp_resource_detector import GoogleCloudResourceDetector
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from fulcra_mcp.http_server import telemetry
from fulcra_mcp.settings import settings

OTEL_VARS = (
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "OTEL_SDK_DISABLED",
    "OTEL_SERVICE_NAME",
    "OTEL_RESOURCE_ATTRIBUTES",
)


@pytest.fixture
def exporters(monkeypatch):
    """Record each exporter's session and keep spans in memory; leave the
    global providers, the metadata server and the real credentials alone."""
    for name in OTEL_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(trace, "set_tracer_provider", lambda provider: None)
    monkeypatch.setattr(metrics, "set_meter_provider", lambda provider: None)
    monkeypatch.setattr(GoogleCloudResourceDetector, "detect", lambda self: Resource.get_empty())
    monkeypatch.setattr(telemetry, "project_from_metadata", lambda: None)
    monkeypatch.setattr(
        "google.auth.default", lambda scopes=None: (AnonymousCredentials(), "proj"))

    recorded = {"sessions": [], "spans": InMemorySpanExporter()}

    def span_exporter(session=None):
        recorded["sessions"].append(session)
        return recorded["spans"]

    def metric_exporter_(session=None):
        recorded["sessions"].append(session)
        return ConsoleMetricExporter(out=io.StringIO())

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", span_exporter)
    monkeypatch.setattr(metric_exporter, "OTLPMetricExporter", metric_exporter_)
    yield recorded


def test_without_an_endpoint_telemetry_is_off(exporters):
    configured = telemetry.configure()
    assert configured.config == telemetry.DISABLED
    assert configured.providers == [] and exporters["sessions"] == []


def test_the_sdk_switch_turns_it_off(exporters, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://telemetry.googleapis.com")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert telemetry.configure().config == telemetry.DISABLED


def test_google_endpoint_signs_requests_and_names_the_project(exporters, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://telemetry.googleapis.com")
    monkeypatch.setattr(settings, "google_cloud_project", "fulcra-proj")
    configured = telemetry.configure()
    try:
        assert configured.config["logs"] is False
        assert configured.config["auto_configure"] is False
        sessions = exporters["sessions"]
        assert len(sessions) == 2 and all(isinstance(s, AuthorizedSession) for s in sessions)
        assert sessions[0] is not sessions[1]
        attributes = configured.config["tracer_provider"].resource.attributes
        assert attributes["gcp.project_id"] == "fulcra-proj"
        assert attributes["service.name"] == telemetry.SERVICE_NAME
    finally:
        configured.shutdown()


def test_a_per_signal_google_endpoint_also_signs(exporters, monkeypatch):
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://telemetry.googleapis.com/v1/traces")
    configured = telemetry.configure()
    try:
        assert all(isinstance(s, AuthorizedSession) for s in exporters["sessions"])
    finally:
        configured.shutdown()


def test_other_endpoints_use_the_exporters_own_session(exporters, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "custom")
    monkeypatch.setattr(settings, "google_cloud_project", None)
    configured = telemetry.configure()
    try:
        assert exporters["sessions"] == [None, None]
        attributes = configured.config["tracer_provider"].resource.attributes
        assert "gcp.project_id" not in attributes
        assert attributes["service.name"] == "custom"
    finally:
        configured.shutdown()


async def test_requests_to_the_app_are_traced(exporters, monkeypatch):
    from fulcra_mcp.http_server.app import create
    from fulcra_mcp.servers import all_servers

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    app = create(all_servers())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:
        response = await client.get("/mcp/server-card")
    assert response.status_code == 200
    app._telemetry["tracer_provider"].force_flush()
    spans = exporters["spans"].get_finished_spans()
    server = [s for s in spans if s.kind == trace.SpanKind.SERVER]
    assert [s.name for s in server] == ["GET /mcp/server-card"]
    assert server[0].attributes["http.response.status_code"] == 200
    app._telemetry["tracer_provider"].shutdown()
    app._telemetry["meter_provider"].shutdown()
