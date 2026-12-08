"""DCR client registrations as plain JSON files, the way the old provider kept them.

The previous OAuth provider stored each dynamically registered client at
``STATE_PATH/<client_id>.json`` (``OAuthClientInformationFull`` as JSON,
unencrypted). Clients such as ChatGPT never register again once they hold a
client_id, so the OIDCProxy must keep finding those files. This store serves
the proxy's client collection from that same place and format, both ways:
existing files are read as they are, and new registrations are written as
plain ``OAuthClientInformationFull`` records the old code could also read.

Registrations never expire and can't be recovered once lost, so they live in
the durable state path rather than in Valkey with the rest of the OAuth state
(see ``oauth.build_client_storage``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import override

import anyio.to_thread
import structlog
from key_value.aio._utils.managed_entry import ManagedEntry
from key_value.aio.stores.base import BaseStore
from mcp.shared.auth import OAuthClientInformationFull

logger = structlog.getLogger(__name__)

# What a file holds: the standard client record only. FastMCP's own fields
# (allowed_redirect_uri_patterns, cimd_*) are set from config on every read or
# are null for registered clients, so they are not written.
_RECORD_FIELDS = frozenset(OAuthClientInformationFull.model_fields)


class LegacyClientFileStore(BaseStore):
    """One ``<key>.json`` per client in ``directory``; collections are ignored,
    so route only the client collection here."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory.resolve()
        super().__init__(stable_api=True)

    def _path(self, key: str) -> Path | None:
        """The file for ``key``, or ``None`` if the key isn't a plain file name
        inside the directory (e.g. a CIMD client id, which is a URL)."""
        if not key or key.startswith(".") or "/" in key or "\\" in key or "\0" in key:
            return None
        path = (self._directory / f"{key}.json").resolve()
        if path.parent != self._directory:
            return None
        return path

    @override
    async def _get_managed_entry(self, *, key: str, collection: str) -> ManagedEntry | None:
        path = self._path(key)
        if path is None:
            return None
        try:
            raw = await anyio.to_thread.run_sync(path.read_text)
            value = json.loads(raw)
        except FileNotFoundError:
            return None
        except Exception as exc:
            logger.error("client_registration_unreadable", client_id=key, exc_info=exc)
            return None
        if not isinstance(value, dict):
            logger.error("client_registration_unreadable", client_id=key, error="not a JSON object")
            return None
        return ManagedEntry(value=value)

    @override
    async def _put_managed_entry(self, *, key: str, collection: str, managed_entry: ManagedEntry) -> None:
        path = self._path(key)
        if path is None:
            raise ValueError(f"not a storable client id: {key!r}")
        record = {k: v for k, v in managed_entry.value.items() if k in _RECORD_FIELDS}
        logger.info(
            "client_registration",
            client_id=key,
            client_name=record.get("client_name"),
            scope=record.get("scope"),
            grant_types=record.get("grant_types"),
            redirect_uris=record.get("redirect_uris"),
        )
        await anyio.to_thread.run_sync(path.write_text, json.dumps(record))

    @override
    async def _delete_managed_entry(self, *, key: str, collection: str) -> bool:
        path = self._path(key)
        if path is None:
            return False
        try:
            await anyio.to_thread.run_sync(path.unlink)
        except FileNotFoundError:
            return False
        return True
