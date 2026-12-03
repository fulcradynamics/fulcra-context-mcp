from pydantic_settings import BaseSettings
from pathlib import Path
from typing import Literal


class Settings(BaseSettings):
    state_path: Path = Path("state/").resolve()
    # The GCS bucket mounted at state_path, if it is one. Records that must be
    # changed atomically across instances go through the GCS API instead of the
    # mount, which can't do that.
    state_bucket: str | None = None
    # Overrides the origin taken from each request's Host (see public_url.py).
    oidc_server_url: str | None = None
    fulcra_environment: str = "stdio"
    fulcra_mcp_variant: Literal["standard", "openai", "claude"] = "standard"
    fulcra_contacts_debug: bool = False
    # Domain verification token from the OpenAI plugin portal, served at
    # /.well-known/openai-apps-challenge; unset serves 404.
    openai_apps_challenge: str | None = None
    port: int = 4499
    oidc_client_id: str | None = None
    fulcra_oidc_domain: str | None = None
    fulcra_api: str | None = None
    log_format: Literal["console", "json"] = "console"
    # Project for Cloud Logging trace correlation (see trace_context.py). With
    # json logs and no value set, it is read from the metadata server.
    google_cloud_project: str | None = None
    # Process-wide bound on every outbound HTTP request (the fulcra-api client
    # uses urllib, which honors socket.setdefaulttimeout).
    http_timeout_seconds: float = 30.0


settings = Settings()
