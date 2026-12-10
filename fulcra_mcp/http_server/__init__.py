"""Serve the MCP servers over HTTP via FastAPI: mounts, OAuth discovery, extra routes and middleware.

Run with `python -m fulcra_mcp.http_server`.
"""

from ..process import configure_process

# Here, so it runs before any submodule imports the servers (and oauth.py).
configure_process()
