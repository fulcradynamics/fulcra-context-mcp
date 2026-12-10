from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    state_path: Path = Path("state/").resolve()
    # The GCS bucket mounted at state_path, if it is one. Records that must be
    # changed atomically across instances go through the GCS API instead of the
    # mount, which can't do that.
    state_bucket: str | None = None
    # The public origin of a hosted server, e.g. https://mcp.fulcradynamics.com.
    # Required when hosted: it is the OAuth issuer, and Auth0 sends the user
    # back to <origin>/callback, which must be on the Auth0 app's allow list.
    oidc_server_url: str | None = None
    fulcra_environment: str = "stdio"
    fulcra_mcp_variant: Literal["fulcra", "openai", "claude", "hermes"] = "fulcra"

    fulcra_contacts_debug: bool = False
    # Domain verification token from the OpenAI plugin portal, served at
    # /.well-known/openai-apps-challenge; unset serves 404.
    openai_apps_challenge: str | None = None
    port: int = 4499
    oidc_client_id: str | None = None
    # Only for a confidential Auth0 app; leave unset for a public (PKCE) one.
    oidc_client_secret: SecretStr | None = None
    fulcra_oidc_domain: str | None = None
    fulcra_api: str | None = None

    # --- Hosted OAuth (see oauth.py) ------------------------------------------
    # Signs the tokens this server issues to MCP clients and, unless
    # oauth_storage_encryption_key is set, keys the encryption of stored OAuth
    # state. Keep it stable: changing it signs every client out.
    jwt_signing_key: SecretStr | None = None
    # A Fernet key (Fernet.generate_key()) for stored OAuth state. Optional.
    oauth_storage_encryption_key: SecretStr | None = None
    # Where OAuth state lives: valkey when VALKEY_HOST is set, otherwise files
    # under state_path/oauth. "memory" loses everything on restart.
    oauth_storage: Literal["valkey", "file", "memory"] | None = None
    valkey_host: str | None = None
    valkey_port: int = 6379
    # Sign in to Valkey with the service account's access token from the
    # metadata server (Memorystore IAM authentication); see valkey_store.py.
    valkey_iam_auth: bool = False
    # TLS to Valkey, on unless turned off (e.g. for a local container).
    # Memorystore's server certificates come from its own CA: put its PEM
    # bundle (`gcloud memorystore instances get-certificate-authority`) here,
    # or the system trust store is used and the handshake fails.
    valkey_tls: bool = True
    valkey_ca_cert: SecretStr | None = None
    # The consent page shown before sending the user to Auth0: on every
    # sign-in, once per client ("remember"), or never.
    oauth_consent: Literal["always", "remember", "never"] = "never"

    log_format: Literal["console", "json"] = "console"
    # Project for Cloud Logging trace correlation (see trace_context.py). With
    # json logs and no value set, it is read from the metadata server.
    google_cloud_project: str | None = None
    # Process-wide bound on every outbound HTTP request (the fulcra-api client
    # uses urllib, which honors socket.setdefaulttimeout).
    http_timeout_seconds: float = 30.0

    @field_validator("fulcra_mcp_variant", mode="before")
    @classmethod
    def _standard_is_fulcra(cls, value):
        """Accept "standard", the default variant's name before it became "fulcra"."""
        return "fulcra" if value == "standard" else value

    @property
    def hosted(self) -> bool:
        return self.fulcra_environment != "stdio"

    @property
    def public_origin(self) -> str:
        """This server's origin, without a trailing slash, for links it makes:
        OIDC_SERVER_URL, or localhost for a server without one (stdio)."""
        if self.oidc_server_url:
            return self.oidc_server_url.rstrip("/")
        return f"http://localhost:{self.port}"


settings = Settings()
