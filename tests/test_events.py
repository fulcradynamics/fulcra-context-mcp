"""Protocol methods run through the real FastMCP/SDK dispatch, with an offline API."""

import json

import pytest
from fastmcp import Client
from mcp.types import Request, RequestParams

from fulcra_mcp.servers.fulcra import create_server
from fulcra_mcp.servers.openai import create_server as create_openai_server

FILTERS = {
    "type": "object",
    "properties": {"data_types": {"type": "array", "items": {"type": "string"}}},
}
CATALOG = [
    {
        "event": "record.write",
        "description": "A record was written",
        "arguments": FILTERS,
    }
]


SHARE_EVENT = {
    "event": "share.received",
    "description": "A datashare was created for you",
    "arguments": {"type": "object", "additionalProperties": False},
}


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


@pytest.mark.parametrize(
    "factory,version",
    [
        (create_server, "2026-07-28"),
        (create_openai_server, "2026-07-28"),
        (create_openai_server, "2025-11-25"),
    ],
)
async def test_share_create_discovery(fake_fulcra, factory, version):
    import jsonschema

    share = SHARE_EVENT
    unknown = {**share, "event": "unsupported.event"}
    fake_fulcra.fulcra_api.return_value = json.dumps(
        CATALOG + [share, unknown]
    ).encode()
    response = await wire(factory, "events/list", {}, version)
    record, discovered = response["result"]["events"]
    assert record["name"] == "record.write"
    assert discovered["name"] == share["event"]
    assert discovered["description"] == share["description"]
    assert discovered["inputSchema"] == share["arguments"]
    assert discovered["delivery"] == ["webhook"]
    payload = {
        "datashare_id": "11111111-1111-4111-8111-111111111111",
        "sharing_fulcra_userid": "22222222-2222-4222-8222-222222222222",
        "sharing_fulcra_user_name": "Synthetic sharer",
        "time_start": None,
        "time_end": "2026-12-31T00:00:00Z",
        "fulcra_data_types": ["Event/example"],
        "share_all_data": False,
    }
    schema = discovered["payloadSchema"]
    assert set(schema["properties"]) == set(payload)
    assert set(schema["required"]) == set(payload)
    jsonschema.validate(payload, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"data_type": "Event/example", "record": {}}, schema)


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


@pytest.fixture
def verified(monkeypatch):
    """Record callback verifications instead of sending challenges."""
    from fulcra_mcp import callback_verification

    calls = []

    async def verify(*args):
        calls.append(args)

    monkeypatch.setattr(callback_verification, "verify", verify)
    return calls


@pytest.mark.parametrize("factory", [create_server, create_openai_server])
@pytest.mark.parametrize(
    "event,arguments",
    [
        ("record.write", {"data_types": ["Event/example"]}),
        ("share.received", {}),
        ("share.received", None),
    ],
)
async def test_subscribe_verifies_callback_before_creating(
    fake_fulcra, factory, verified, event, arguments
):
    import base64

    from conftest import FAKE_USER_ID

    secret = "whsec_" + base64.b64encode(b"x" * 32).decode()
    saved = {}

    def backend(path, method="GET", data=None):
        if path.endswith("/events"):
            return json.dumps(CATALOG + [SHARE_EVENT]).encode()
        assert method == "POST"
        if path.endswith("/id"):
            assert not verified
            return json.dumps({"id": "11111111-1111-4111-8111-111111111111"}).encode()
        assert verified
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
                "name": event,
                **({"arguments": arguments} if arguments is not None else {}),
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
    assert verified == [
        (
            FAKE_USER_ID,
            "11111111-1111-4111-8111-111111111111",
            "https://example.com/callback",
            secret,
        )
    ]
    assert saved["delivery_format"] == "mcp" and "callback_verification" not in saved
    assert saved["event"] == event
    assert saved["arguments"] == (arguments or {})
    assert saved["secret"] == secret and secret not in json.dumps(subscribed)


@pytest.mark.parametrize("factory", [create_server, create_openai_server])
@pytest.mark.parametrize(
    "event,stored,arguments",
    [
        (
            "record.write",
            {"data_types": ["Event/a", "Metric/b"]},
            {
                "data_types": ["Metric/b", "Event/a", "Event/a"],
                "fulcra_userid": "00000000-0000-0000-0000-00000000f00d",
            },
        ),
        ("share.received", None, {}),
    ],
)
async def test_unsubscribe_resolves_owned_tuple_with_normalized_filters(
    fake_fulcra, factory, event, stored, arguments
):
    from conftest import FAKE_USER_ID

    subscription = {
        "id": "11111111-1111-4111-8111-111111111111",
        "fulcra_userid": FAKE_USER_ID,
        "url": "https://example.com/callback",
        "event": event,
        "arguments": stored,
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
                "name": event,
                "arguments": arguments,
                "delivery": {"url": "https://example.com/callback"},
            },
        )
    assert response.get("resultType", "complete") == "complete"
    assert deleted == ["/input/v1/webhook/" + subscription["id"]]


@pytest.mark.parametrize(
    "factory,code", [(create_server, -32027), (create_openai_server, -32015)]
)
async def test_callback_errors_use_profile_codes_without_creating(
    fake_fulcra, factory, code, monkeypatch
):
    import base64

    from fulcra_mcp import callback_verification
    from mcp.shared.exceptions import MCPError

    async def verify(*args):
        raise callback_verification.CallbackError("challenge_failed")

    monkeypatch.setattr(callback_verification, "verify", verify)
    secret = "whsec_" + base64.b64encode(b"z" * 32).decode()
    fake_fulcra.fulcra_api.side_effect = [
        json.dumps(CATALOG).encode(),
        json.dumps({"id": "11111111-1111-4111-8111-111111111111"}).encode(),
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
    assert fake_fulcra.fulcra_api.call_count == 2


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

    from fulcra_mcp.http_server.asgi import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post(
            path, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
        )
    assert response.status_code == 401


async def test_backend_rejection_of_subscription_is_reported(fake_fulcra, verified):
    import base64
    import io
    from urllib.error import HTTPError

    from mcp.shared.exceptions import MCPError

    fake_fulcra.fulcra_api.side_effect = [
        json.dumps(CATALOG).encode(),
        json.dumps({"id": "11111111-1111-4111-8111-111111111111"}).encode(),
        HTTPError(
            "https://example.com", 422, "Unsupported option", {}, io.BytesIO(b"{}")
        ),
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
    assert error.value.code == -32602
    assert [c.kwargs["method"] for c in fake_fulcra.fulcra_api.call_args_list] == [
        "GET",
        "POST",
        "POST",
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


@pytest.mark.parametrize("factory", [create_server, create_openai_server])
@pytest.mark.parametrize(
    "name,arguments,include_share,code",
    [
        ("share.received", {"data_types": ["Event/example"]}, True, -32602),
        (
            "share.received",
            {"fulcra_userid": "22222222-2222-4222-8222-222222222222"},
            True,
            -32602,
        ),
        ("share.received", {}, False, -32023),
        ("unsupported.event", {}, True, -32023),
    ],
)
async def test_event_subscription_rejections(
    fake_fulcra, factory, verified, name, arguments, include_share, code
):
    from mcp.shared.exceptions import MCPError

    catalog = CATALOG + ([SHARE_EVENT] if include_share else [])
    catalog += [{**SHARE_EVENT, "event": "unsupported.event"}]
    fake_fulcra.fulcra_api.return_value = json.dumps(catalog).encode()
    async with Client(factory()) as client:
        with pytest.raises(MCPError) as error:
            await request(
                client,
                "events/subscribe",
                {
                    "name": name,
                    "arguments": arguments,
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://example.com/callback",
                        "secret": "whsec_" + "eHh4" * 8,
                    },
                },
            )
    assert error.value.code == code
    assert not verified
    fake_fulcra.fulcra_api.assert_called_once_with(
        "/input/v1/webhook/events", method="GET", data=None
    )


async def test_openai_legacy_wire_supports_event_discovery(fake_fulcra):
    fake_fulcra.fulcra_api.return_value = json.dumps(CATALOG).encode()
    response = await wire(create_openai_server, "events/list", {}, "2025-11-25")
    assert [e["name"] for e in response["result"]["events"]] == ["record.write"]
