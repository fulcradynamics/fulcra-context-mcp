"""Process-wide setup shared by the stdio and HTTP entry points."""

import socket

from .logging_config import configure_logging
from .settings import settings


def configure_process() -> None:
    """Call before importing the servers: building the OAuth provider (oauth.py)
    logs, and those lines must already go to stderr in the configured format."""
    configure_logging(settings.log_format)
    # Fulcra API requests time out on their httpx client (credentials.py) and
    # storage uploads on theirs (file_transfer.py). This bounds the rest, which
    # use plain sockets (the state bucket's google-cloud-storage client, among
    # others), so a stalled upstream cannot hold a worker forever.
    socket.setdefaulttimeout(settings.http_timeout_seconds)
