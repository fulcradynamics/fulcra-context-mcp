"""Protocol methods run through the real FastMCP/SDK dispatch, with an offline API."""

import json

import pytest
from fastmcp import Client
from mcp.types import Request, RequestParams

from fulcra_mcp.endpoint import create_server
from fulcra_mcp.openai_endpoint import create_openai_server

FILTERS = {
    "type": "object",
    "properties": {"data_types": {"type": "array", "items": {"type": "string"}}},
}
CATALOG = [
    {
        "event": "record.write",
        "description": "A record was written",
        "arguments": FILTERS,
        "callback_verification": True,
    }
]


class RawParams(RequestParams):
    model_config = {"extra": "allow"}


async def request(client, method, params=None):
    from pydantic import TypeAdapter

    return await client.session.send_request(
        Request(method=method, params=RawParams(**(params or {}))), TypeAdapter(dict)
    )


@pytest.mark.parametrize("factory", [create_server, create_openai_server])
async def test_event_catalog_is_webhook_catalog_not_data_types(fake_fulcra, factory):
    fake_fulcra.fulcra_api.return_value = json.dumps(CATALOG).encode()
    async with Client(factory()) as client:
        result = await request(client, "events/list")
        assert not {"events/list", "events/subscribe", "events/unsubscribe"} & {
            t.name for t in await client.list_tools()
        }
    assert result["events"] == [
        {
            "name": "record.write",
            "description": "A record was written",
            "delivery": ["webhook"],
            "inputSchema": FILTERS,
            "payloadSchema": {
                "type": "object",
                "properties": {
                    "data_type": {"type": "string"},
                    "record": {"type": "object"},
                },
                "required": ["data_type", "record"],
            },
        }
    ]
    fake_fulcra.fulcra_api.assert_called_once_with(
        "/input/v1/webhook/events", method="GET", data=None
    )


async def wire(factory, method, params, version="2026-07-28"):
    import httpx

    server = factory()
    server.auth = (
        None  # In-process wire fixture only; hosted auth is tested separately.
    )
    app = server.http_app(path="/mcp", stateless_http=True, json_response=True)
    headers = {
        "Accept": "application/json, text/event-stream",
        "mcp-protocol-version": version,
        "Mcp-Method": method,
    }
    if version == "2026-07-28":
        params = {
            **params,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": version,
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        }
    if "name" in params:
        headers["Mcp-Name"] = params["name"]
    async with app.lifespan(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "factory,version",
    [
        (create_server, "2026-07-28"),
        (create_openai_server, "2026-07-28"),
        (create_openai_server, "2025-11-25"),
    ],
)
async def test_event_advertisement_is_endpoint_specific(factory, version):
    params = (
        {}
        if version == "2026-07-28"
        else {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "offline-test", "version": "1"},
        }
    )
    response = await wire(
        factory,
        "server/discover" if version == "2026-07-28" else "initialize",
        params,
        version,
    )
    caps = response["result"]["capabilities"]
    if factory is create_openai_server:
        assert caps["events"] == {}
        assert "io.modelcontextprotocol/events" not in caps.get("extensions", {})
    else:
        assert caps["extensions"]["io.modelcontextprotocol/events"] == {}
        assert "events" not in caps


@pytest.mark.parametrize("factory", [create_server, create_openai_server])
async def test_subscribe_uses_backend_verification_and_persistent_expiry(
    fake_fulcra, factory
):
    import base64

    secret = "whsec_" + base64.b64encode(b"x" * 32).decode()
    saved = {}

    def backend(path, method="GET", data=None):
        if path.endswith("/events"):
            return json.dumps(CATALOG).encode()
        assert method == "POST"
        saved.update(data)
        return json.dumps(
            {
                "id": "11111111-1111-4111-8111-111111111111",
                "expires_at": data["expires_at"],
            }
        ).encode()

    fake_fulcra.fulcra_api.side_effect = backend
    async with Client(factory()) as client:
        subscribed = await request(
            client,
            "events/subscribe",
            {
                "name": "record.write",
                "arguments": {"data_types": ["Event/example"]},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://example.com/callback",
                    "secret": secret,
                },
                "ttlMs": 3600000,
            },
        )
    assert subscribed["id"] == "11111111-1111-4111-8111-111111111111"
    assert subscribed["refreshBefore"] == saved["expires_at"]
    assert subscribed["cursor"] is None and subscribed["truncated"] is False
    assert (
        saved["callback_verification"] == "mcp_events"
        and saved["delivery_format"] == "mcp"
    )
    assert saved["arguments"] == {"data_types": ["Event/example"]}
    assert saved["secret"] == secret and secret not in json.dumps(subscribed)


@pytest.mark.parametrize("factory", [create_server, create_openai_server])
async def test_unsubscribe_resolves_owned_tuple_with_normalized_filters(
    fake_fulcra, factory
):
    from conftest import FAKE_USER_ID

    subscription = {
        "id": "11111111-1111-4111-8111-111111111111",
        "fulcra_userid": FAKE_USER_ID,
        "url": "https://example.com/callback",
        "event": "record.write",
        "arguments": {"data_types": ["Event/a", "Metric/b"]},
    }
    deleted = []

    def backend(path, method="GET", data=None):
        if method == "DELETE":
            deleted.append(path)
            return b""
        return json.dumps([subscription]).encode()

    fake_fulcra.fulcra_api.side_effect = backend
    async with Client(factory()) as client:
        response = await request(
            client,
            "events/unsubscribe",
            {
                "name": "record.write",
                "arguments": {
                    "data_types": ["Metric/b", "Event/a", "Event/a"],
                    "fulcra_userid": FAKE_USER_ID,
                },
                "delivery": {"url": "https://example.com/callback"},
            },
        )
    assert response.get("resultType", "complete") == "complete"
    assert deleted == ["/input/v1/webhook/" + subscription["id"]]


@pytest.mark.parametrize(
    "factory,code", [(create_server, -32027), (create_openai_server, -32015)]
)
async def test_callback_errors_use_profile_codes_without_response_or_secret(
    fake_fulcra, factory, code
):
    import base64

    from conftest import http_error
    from mcp.shared.exceptions import MCPError

    secret = "whsec_" + base64.b64encode(b"z" * 32).decode()
    fake_fulcra.fulcra_api.side_effect = [
        json.dumps(CATALOG).encode(),
        http_error(422, b'{"detail":"callback verification failed: challenge_failed"}'),
    ]
    async with Client(factory()) as client:
        with pytest.raises(MCPError) as error:
            await request(
                client,
                "events/subscribe",
                {
                    "name": "record.write",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://example.com/callback",
                        "secret": secret,
                    },
                },
            )
    assert error.value.code == code
    assert error.value.data == {"reason": "challenge_failed"}
    assert secret not in str(error.value)


@pytest.mark.parametrize("method", ["events/poll", "events/stream"])
async def test_other_delivery_methods_are_not_registered(method):
    from mcp.shared.exceptions import MCPError

    async with Client(create_server()) as client:
        with pytest.raises(MCPError) as error:
            await request(client, method)
    assert error.value.code == -32601


@pytest.mark.parametrize(
    "method", ["events/list", "events/subscribe", "events/unsubscribe"]
)
@pytest.mark.parametrize("path", ["/mcp", "/openai/mcp"])
async def test_hosted_event_methods_require_auth(method, path):
    import httpx

    from fulcra_mcp.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post(
            path, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
        )
    assert response.status_code == 401


async def test_old_backend_cannot_silently_skip_callback_verification(fake_fulcra):
    import base64

    from mcp.shared.exceptions import MCPError

    old_catalog = [
        {k: v for k, v in entry.items() if k != "callback_verification"}
        for entry in CATALOG
    ]
    fake_fulcra.fulcra_api.side_effect = [
        json.dumps(old_catalog).encode(),
        b'{"id":"unverified","expires_at":"2026-12-06T00:00:00Z"}',
    ]
    async with Client(create_server()) as client:
        with pytest.raises(MCPError) as error:
            await request(
                client,
                "events/subscribe",
                {
                    "name": "record.write",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://example.com/callback",
                        "secret": "whsec_" + base64.b64encode(b"q" * 32).decode(),
                    },
                },
            )
    assert error.value.code == -32026
    assert [c.kwargs["method"] for c in fake_fulcra.fulcra_api.call_args_list] == [
        "GET"
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"url": "http://example.com/callback"},
        {"url": "https://user:password@example.com/callback"},
        {"url": "https://example.com/callback#fragment"},
        {"secret": "not-a-standard-key"},
    ],
)
async def test_invalid_callback_inputs_do_not_create_subscriptions(fake_fulcra, change):
    import base64

    from mcp.shared.exceptions import MCPError

    fake_fulcra.fulcra_api.return_value = json.dumps(CATALOG).encode()
    delivery = {
        "mode": "webhook",
        "url": "https://example.com/callback",
        "secret": "whsec_" + base64.b64encode(b"p" * 32).decode(),
        **change,
    }
    async with Client(create_server()) as client:
        with pytest.raises(MCPError) as error:
            await request(
                client,
                "events/subscribe",
                {"name": "record.write", "delivery": delivery},
            )
    assert error.value.code == -32602
    assert delivery["secret"] not in str(error.value)
    assert all(
        c.kwargs["method"] == "GET" for c in fake_fulcra.fulcra_api.call_args_list
    )


async def test_unsubscribe_does_not_use_another_owners_subscription(fake_fulcra):
    from mcp.shared.exceptions import MCPError

    fake_fulcra.fulcra_api.return_value = json.dumps(
        [
            {
                "id": "11111111-1111-4111-8111-111111111111",
                "fulcra_userid": "someone-else",
                "event": "record.write",
                "url": "https://example.com/callback",
                "arguments": {},
            }
        ]
    ).encode()
    async with Client(create_server()) as client:
        with pytest.raises(MCPError) as error:
            await request(
                client,
                "events/unsubscribe",
                {
                    "name": "record.write",
                    "delivery": {"url": "https://example.com/callback"},
                },
            )
    assert error.value.code == -32023
    assert [c.kwargs["method"] for c in fake_fulcra.fulcra_api.call_args_list] == [
        "GET"
    ]


async def test_unsubscribe_rejects_scalar_filters_before_deleting(fake_fulcra):
    from conftest import FAKE_USER_ID
    from mcp.shared.exceptions import MCPError

    fake_fulcra.fulcra_api.return_value = json.dumps(
        [
            {
                "id": "11111111-1111-4111-8111-111111111111",
                "fulcra_userid": FAKE_USER_ID,
                "event": "record.write",
                "url": "https://example.com/callback",
                "arguments": {"data_types": ["a", "b"]},
            }
        ]
    ).encode()
    async with Client(create_server()) as client:
        with pytest.raises(MCPError) as error:
            await request(
                client,
                "events/unsubscribe",
                {
                    "name": "record.write",
                    "arguments": {"data_types": "ab"},
                    "delivery": {"url": "https://example.com/callback"},
                },
            )
    assert error.value.code == -32602
    fake_fulcra.fulcra_api.assert_not_called()


async def test_openai_legacy_wire_supports_event_discovery(fake_fulcra):
    fake_fulcra.fulcra_api.return_value = json.dumps(CATALOG).encode()
    response = await wire(create_openai_server, "events/list", {}, "2025-11-25")
    assert [e["name"] for e in response["result"]["events"]] == ["record.write"]
