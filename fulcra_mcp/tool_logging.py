"""One structured log line per MCP tool call.

Logs who called which tool through which endpoint, how long it took, how big
the result was and how it ended. Argument values are never logged: they carry
the user's data (message bodies, file contents, record fields). Only argument
names are, which is enough to tell which options a client uses.
"""

import time

import structlog
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from mcp.server.auth.middleware.auth_context import get_access_token

logger = structlog.get_logger(__name__)

# The Fulcra user id in a Fulcra (Auth0) access token; fulcra-api's
# get_fulcra_userid reads the same claim.
FULCRA_USERID_CLAIM = "fulcradynamics.com/userid"


def _result_chars(result) -> int | None:
    """Characters of text the result puts in the model's context."""
    if not isinstance(result, ToolResult):
        return None
    return sum(len(getattr(block, "text", "") or "") for block in result.content or ())


class ToolCallLogging(Middleware):
    def __init__(self, endpoint: str):
        self.endpoint = endpoint

    async def on_call_tool(self, context, call_next):
        token = get_access_token()
        fields = {
            "tool": context.message.name,
            "endpoint": self.endpoint,
            "arguments": sorted((context.message.arguments or {}).keys()),
            "client_id": token.client_id if token else None,
            "fulcra_userid": (token.claims or {}).get(FULCRA_USERID_CLAIM) if token else None,
        }
        start = time.perf_counter()
        try:
            result = await call_next(context)
        except Exception as exc:
            # FastMCP wraps an unexpected exception in a ToolError chained from
            # it (and logs its traceback itself). A ToolError with no cause is
            # one a tool raised on purpose: a refusal the client sees as text.
            cause = exc.__cause__ if isinstance(exc, ToolError) else exc
            failure = dict(
                fields,
                duration_ms=round((time.perf_counter() - start) * 1000, 1),
                error_type=type(cause or exc).__name__,
                error=str(cause or exc)[:300],
            )
            if cause is None:
                logger.warning("tool_call_refused", **failure)
            else:
                logger.error("tool_call_failed", **failure)
            raise
        logger.info(
            "tool_call",
            **fields,
            duration_ms=round((time.perf_counter() - start) * 1000, 1),
            result_chars=_result_chars(result),
        )
        return result
