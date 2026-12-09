"""Process-wide setup shared by the stdio and HTTP entry points."""

import socket

from .logging_config import configure_logging
from .settings import settings


def configure_process() -> None:
    """Call before importing the servers: building the OAuth provider (oauth.py)
    logs, and those lines must already go to stderr in the configured format."""
    configure_logging(settings.log_format)
    # The Fulcra client has no per-request timeout; bound every outbound request
    # so a stalled upstream cannot hold a worker (or the event loop) forever.
    socket.setdefaulttimeout(settings.http_timeout_seconds)
