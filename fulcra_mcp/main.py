"""Run one MCP server over stdio. The hosted HTTP server is `python -m fulcra_mcp.http_server`."""

import sys

from .process import configure_process
from .settings import settings

configure_process()

from .servers import create_server  # noqa: E402


def main():
    if settings.hosted:
        sys.exit(
            f"FULCRA_ENVIRONMENT={settings.fulcra_environment} is hosted; "
            "serve it over HTTP with `python -m fulcra_mcp.http_server`."
        )
    from .credentials import close_http_client

    try:
        create_server(settings.fulcra_mcp_variant).run()
    finally:
        close_http_client()


if __name__ == "__main__":
    main()
