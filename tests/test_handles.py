"""PLAT-1220: tools taking a Fulcra user ID also accept a handle.

They run on a real SDK client, so these check the requests actually sent."""

import json

import httpx
import pytest
from fastmcp import Client

import fulcra_mcp.tools as tools
from fulcra_mcp.tools import tools_mcp

from conftest import real_sdk, serving

ALICE = "4f7e3d16-62a2-4c70-9511-0aae86a3de44"
BOB = "642f37c8-67aa-4758-8cc9-9368b47dd766"
HANDLES = {"alice": ALICE, "bob": BOB}


class Server:
    """Answers user lookups, keeping them apart from the other requests."""

    def __init__(self):
        self.lookups: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.answers: dict[str, httpx.Response] = {}

    def __call__(self, request):
        path = request.url.path
        if path == "/user/v1/lookup":
            wanted = json.loads(request.content)
            self.lookups.append(wanted)
            return httpx.Response(200, json=[
                {"fulcra_userid": user_id, "handle": handle}
                for handle, user_id in HANDLES.items()
                if handle in wanted["handles"] or user_id in wanted["fulcra_userids"]
            ])
        self.requests.append(request)
        if path in self.answers:
            return self.answers[path]
        return httpx.Response(200, json={"datashare": {
            "datashare_id": "s", "permissions": json.loads(request.content or b"{}").get("permissions"),
        }} if request.method == "POST" else [])


@pytest.fixture
def server(monkeypatch):
    server = Server()
    monkeypatch.setattr(tools, "get_async_fulcra_object", serving(lambda: real_sdk(server)))
    return server


async def call(tool, **arguments) -> str:
    async with Client(tools_mcp) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    return result.content[0].text


SHARE = {"name": "Notes", "file_paths": ["/notes/"]}


async def test_create_share_by_handle(server):
    text = await call("create_share", with_user_ids=["@Bob", ALICE], **SHARE)

    assert server.lookups == [{"fulcra_userids": [], "handles": ["bob"]}]
    [request] = server.requests
    assert json.loads(request.content)["permissions"] == [
        {"allowed_fulcra_userid": BOB}, {"allowed_fulcra_userid": ALICE},
    ]
    assert json.loads(text.removeprefix("Created share: "))["with_user_ids"] == [BOB, ALICE]


async def test_create_share_with_an_unknown_handle_shares_nothing(server):
    text = await call("create_share", with_user_ids=["alice", "alcie", "bbo"], **SHARE)

    assert text.startswith("No Fulcra user has these handles: 'alcie', 'bbo'. Nothing was done.")
    assert server.requests == []


async def test_create_share_by_user_id_looks_nobody_up(server):
    await call("create_share", with_user_ids=[ALICE], **SHARE)

    assert server.lookups == []
    assert len(server.requests) == 1


async def test_a_failed_lookup_is_reported_and_shares_nothing(server, monkeypatch):
    sent = []

    def fail(request):
        sent.append(request.url.path)
        return httpx.Response(500, json={"detail": "boom"})

    monkeypatch.setattr(tools, "get_async_fulcra_object", serving(lambda: real_sdk(fail)))
    text = await call("create_share", with_user_ids=["alice"], **SHARE)

    assert "HTTP 500" in text
    assert set(sent) == {"/user/v1/lookup"}
