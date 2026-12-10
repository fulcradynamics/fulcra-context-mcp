"""OpenTelemetry traces and metrics for FastAPI's native instrumentation.

Off unless an OTLP endpoint is configured the usual way, with
``OTEL_EXPORTER_OTLP_ENDPOINT`` (or ``OTEL_EXPORTER_OTLP_{TRACES,METRICS}_ENDPOINT``);
the other standard ``OTEL_*`` variables (service name, resource attributes,
sampler, headers, timeouts) apply too.

FastAPI's own ``auto_configure`` builds plain OTLP/HTTP exporters, but Google
Cloud's Telemetry API (``https://telemetry.googleapis.com``) wants an OAuth
token that expires, and a ``gcp.project_id`` resource attribute. So the
providers are built here: an endpoint on googleapis.com is sent through a
``google-auth`` session using Application Default Credentials (on Cloud Run,
the service account), and any other endpoint (e.g. a local collector) gets a
plain one.

Logs are not exported: structlog's JSON on stderr already reaches Cloud Logging.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests
from fastapi.telemetry import TelemetryConfig
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider

from ..settings import settings
from ..trace_context import project_from_metadata

SERVICE_NAME = "fulcra-context-mcp"
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]

DISABLED: TelemetryConfig = {
    "tracing": False,
    "metrics": False,
    "logs": False,
    "auto_configure": False,
}


@dataclass
class Telemetry:
    """The config to pass to ``FastAPI(telemetry=...)`` and the providers to
    shut down (flushing what's pending) when the app stops; FastAPI never shuts
    down providers it is given."""

    config: TelemetryConfig
    providers: list = field(default_factory=list)

    def shutdown(self) -> None:
        for provider in self.providers:
            provider.shutdown()


def _endpoints() -> list[str]:
    """The trace and metric endpoints the exporters will use, as they resolve
    them; empty if none is configured."""
    base = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    return [
        endpoint
        for signal in ("TRACES", "METRICS")
        if (endpoint := os.getenv(f"OTEL_EXPORTER_OTLP_{signal}_ENDPOINT") or base)
    ]


def _sessions(endpoints: list[str]) -> Callable[[], requests.Session | None]:
    """Makes a session per exporter (each exports from its own thread) that
    signs requests with Application Default Credentials, when sending to
    Google; otherwise ``None``, the exporter's own."""
    if not any((urlsplit(e).hostname or "").endswith(".googleapis.com") for e in endpoints):
        return lambda: None
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    credentials, _ = google.auth.default(scopes=GOOGLE_SCOPES)
    return lambda: AuthorizedSession(credentials)


def _resource() -> Resource:
    from opentelemetry.resourcedetector.gcp_resource_detector import (
        GoogleCloudResourceDetector,
    )

    attributes = {}
    if project := settings.google_cloud_project or project_from_metadata():
        # The Telemetry API files the data under this project.
        attributes["gcp.project_id"] = project
    # Resource.create adds OTEL_RESOURCE_ATTRIBUTES and OTEL_SERVICE_NAME.
    resource = GoogleCloudResourceDetector().detect().merge(Resource.create(attributes))
    if str(resource.attributes.get("service.name", "")).startswith("unknown_service"):
        resource = resource.merge(Resource({"service.name": SERVICE_NAME}))
    return resource


def configure() -> Telemetry:
    """Build the trace and meter providers from the environment and make them
    global; or, with no endpoint configured, turn FastAPI's telemetry off."""
    endpoints = _endpoints()
    if not endpoints or os.getenv("OTEL_SDK_DISABLED", "").lower() == "true":
        return Telemetry(config=dict(DISABLED))

    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    session = _sessions(endpoints)
    resource = _resource()

    tracer_provider = TracerProvider(resource=resource, shutdown_on_exit=False)
    # No endpoint argument: each exporter resolves its own from the environment.
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(session=session())))
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter(session=session()))],
        shutdown_on_exit=False,
    )
    trace.set_tracer_provider(tracer_provider)
    metrics.set_meter_provider(meter_provider)

    return Telemetry(
        config={
            "tracer_provider": tracer_provider,
            "meter_provider": meter_provider,
            "logs": False,
            "auto_configure": False,
        },
        providers=[tracer_provider, meter_provider],
    )
