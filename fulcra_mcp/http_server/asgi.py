"""The hosted ASGI app, serving every MCP server variant."""

from ..servers import all_servers
from .app import create

app = create(all_servers())
