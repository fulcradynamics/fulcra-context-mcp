"""The MCP server's version info in the User-Agent of its Fulcra API requests.
"""

from fulcra_api.user_agent import build_user_agent

from .server_info import version
from .settings import settings


def user_agent_extra() -> str:
    """E.g. `fulcra-context-mcp/1.2.5 (hosted)` or `... (stdio)`."""
    transport = "stdio" if settings.fulcra_environment == "stdio" else "hosted"
    return f"fulcra-context-mcp/{version()} ({transport})"


def user_agent() -> str:
    """The full User-Agent, for requests the server makes without fulcra-api."""
    return build_user_agent(user_agent_extra())
