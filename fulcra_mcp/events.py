"""Webhook-only MCP Events, backed by the authenticated webhook API."""

import asyncio
import base64
import binascii
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Literal
from fulcra_api.exceptions import FulcraAPIError
from urllib.parse import urlsplit
from uuid import UUID

import jsonschema
from fastmcp.server.extensions import MethodBinding, ServerExtension
from mcp.shared.exceptions import MCPError
from mcp.types import RequestParams
from pydantic import BaseModel, Field, SecretStr

from . import callback_verification, tools
from .tools import _webhook_json

EVENTS_EXTENSION = "io.modelcontextprotocol/events"
EVENTS_VERSION = "2026-07-28"
PAYLOAD_SCHEMAS = {
    "record.write": {
        "type": "object",
        "properties": {"data_type": {"type": "string"}, "record": {"type": "object"}},
        "required": ["data_type", "record"],
    },
    "share.received": {
        "type": "object",
        "properties": {
            "datashare_id": {"type": "string", "format": "uuid"},
            "sharing_fulcra_userid": {"type": "string", "format": "uuid"},
            "sharing_fulcra_user_name": {"type": "string"},
            "time_start": {"type": ["string", "null"], "format": "date-time"},
            "time_end": {"type": ["string", "null"], "format": "date-time"},
            "fulcra_data_types": {"type": "array", "items": {"type": "string"}},
            "share_all_data": {"type": "boolean"},
        },
        "required": [
            "datashare_id",
            "sharing_fulcra_userid",
            "sharing_fulcra_user_name",
            "time_start",
            "time_end",
            "fulcra_data_types",
            "share_all_data",
        ],
    },
}


def result(context, **fields):
    if context.protocol_version >= EVENTS_VERSION:
        return {"resultType": "complete", **fields}
    return fields


def protocol_errors(handler):
    @wraps(handler)
    async def wrapped(self, *args):
        try:
            return await handler(self, *args)
        except FulcraAPIError as exc:
            code = {
                401: -32024,
                403: -32024,
                404: -32023,
                422: -32602,
                429: -32025,
            }.get(exc.status_code, -32603)
            raise MCPError(
                code=code,
                message="Webhook API request failed.",
                data={"httpStatus": exc.status_code},
            ) from None

    return wrapped


class Callback(BaseModel):
    mode: Literal["webhook"]
    url: str
    secret: SecretStr


class SubscribeParams(RequestParams):
    name: str
    arguments: dict = Field(default_factory=dict)
    delivery: Callback
    cursor: str | None = None
    max_age_ms: int | None = Field(default=None, alias="maxAgeMs")
    ttl_ms: int | None = Field(default=86_400_000, alias="ttlMs", gt=0)


class DeliveryAddress(BaseModel):
    url: str
    mode: Literal["webhook"] | None = None


class UnsubscribeParams(RequestParams):
    name: str
    arguments: dict = Field(default_factory=dict)
    delivery: DeliveryAddress


def normalized_arguments(arguments, owner):
    """Compare the webhook API's set-valued record.write filters."""
    normalized = {key: value for key, value in (arguments or {}).items() if value != []}
    for key in ("data_types", "tags", "sources"):
        if key in normalized:
            values = normalized[key]
            if not isinstance(values, list) or any(
                not isinstance(value, str) for value in values
            ):
                raise ValueError("Expected string-list filters.")
            if key == "tags":
                values = [str(UUID(value)) for value in values]
            normalized[key] = sorted(set(values))
    if normalized.get("fulcra_userid"):
        user = str(UUID(normalized["fulcra_userid"]))
        if user == owner:
            del normalized["fulcra_userid"]
        else:
            normalized["fulcra_userid"] = user
    return normalized


def callback_url(value):
    try:
        url = urlsplit(value)
        if (
            url.scheme == "https"
            and url.hostname
            and not (url.username or url.password or url.fragment)
        ):
            _ = url.port
            return value
    except ValueError:
        pass
    raise MCPError(
        code=-32602,
        message="Expected an HTTPS callback without credentials or a fragment.",
    )


class WebhookEvents(ServerExtension):
    identifier = EVENTS_EXTENSION

    def __init__(
        self,
        protocol_versions: frozenset[str] | None = frozenset({EVENTS_VERSION}),
        callback_error_code=-32027,
    ):
        self.protocol_versions = protocol_versions
        self.callback_error_code = callback_error_code

    def methods(self):
        return [
            MethodBinding(
                "events/list", RequestParams, self.list_events, self.protocol_versions
            ),
            MethodBinding(
                "events/subscribe",
                SubscribeParams,
                self.subscribe,
                self.protocol_versions,
            ),
            MethodBinding(
                "events/unsubscribe",
                UnsubscribeParams,
                self.unsubscribe,
                self.protocol_versions,
            ),
        ]

    @protocol_errors
    async def subscribe(self, context, params):
        catalog = await asyncio.to_thread(_webhook_json, "/input/v1/webhook/events")
        event = next(
            (
                e
                for e in catalog
                if e["event"] == params.name and e["event"] in PAYLOAD_SCHEMAS
            ),
            None,
        )
        if event is None:
            raise MCPError(
                code=-32023, message="Unknown event.", data={"kind": "event"}
            )

        try:
            jsonschema.validate(params.arguments, event["arguments"])
        except jsonschema.ValidationError:
            raise MCPError(
                code=-32602, message="Invalid event filter arguments."
            ) from None
        secret = params.delivery.secret.get_secret_value()
        try:
            key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
        except (ValueError, binascii.Error):
            key = b""
        if not secret.startswith("whsec_") or not 24 <= len(key) <= 64:
            raise MCPError(
                code=-32602,
                message="Expected a whsec_ signing key containing 24–64 bytes.",
            )
        ttl = max(60_000, min(params.ttl_ms or 86_400_000, 86_400_000))
        expires = datetime.now(timezone.utc) + timedelta(milliseconds=ttl)
        url = callback_url(params.delivery.url)
        identity = {"url": url, "event": params.name, "arguments": params.arguments}
        subscription_id = (
            await asyncio.to_thread(
                _webhook_json, "/input/v1/webhook/id", "POST", identity
            )
        )["id"]
        owner = await asyncio.to_thread(tools.get_fulcra_object().get_fulcra_userid)
        try:
            await callback_verification.verify(owner, subscription_id, url, secret)
        except callback_verification.CallbackError as error:
            raise MCPError(
                code=self.callback_error_code,
                message="Callback verification failed.",
                data={"reason": error.reason},
            ) from None
        subscription = await asyncio.to_thread(
            _webhook_json,
            "/input/v1/webhook",
            "POST",
            {
                **identity,
                "secret": secret,
                "delivery_format": "mcp",
                "expires_at": expires.isoformat(),
            },
        )
        return result(
            context,
            id=subscription["id"],
            refreshBefore=subscription["expires_at"],
            cursor=None,
            truncated=False,
        )

    @protocol_errors
    async def unsubscribe(self, context, params):
        api = tools.get_fulcra_object()
        owner = await asyncio.to_thread(api.get_fulcra_userid)
        try:
            arguments = normalized_arguments(params.arguments, owner)
        except (TypeError, ValueError):
            raise MCPError(
                code=-32602, message="Invalid event filter arguments."
            ) from None
        url = callback_url(params.delivery.url)
        subscriptions = await asyncio.to_thread(_webhook_json, "/input/v1/webhook")
        subscription = next(
            (
                s
                for s in subscriptions
                if s["fulcra_userid"] == owner
                and s["url"] == url
                and s["event"] == params.name
                and normalized_arguments(s.get("arguments"), owner) == arguments
            ),
            None,
        )
        if subscription is None:
            raise MCPError(
                code=-32023,
                message="Subscription not found.",
                data={"kind": "subscription"},
            )
        await asyncio.to_thread(
            api.fulcra_api, "/input/v1/webhook/" + subscription["id"], method="DELETE"
        )
        return result(context)

    @protocol_errors
    async def list_events(self, context, params):
        catalog = await asyncio.to_thread(_webhook_json, "/input/v1/webhook/events")
        return result(
            context,
            events=[
                {
                    "name": entry["event"],
                    "description": entry["description"],
                    "delivery": ["webhook"],
                    "inputSchema": entry["arguments"],
                    "payloadSchema": PAYLOAD_SCHEMAS[entry["event"]],
                }
                for entry in catalog
                if entry["event"] in PAYLOAD_SCHEMAS
            ],
        )
