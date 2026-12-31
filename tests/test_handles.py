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


# --- reading another user's data ---------------------------------------------

RANGE = {"start_time": "2026-06-01T00:00:00Z", "end_time": "2026-06-02T00:00:00Z"}
READS = {
    "get_workouts": RANGE,
    "get_data_catalog": {},
    "get_time_series": {"data_type": "HeartRate", **RANGE},
    "get_records": {"data_type": "HeartRate", **RANGE},
    "get_data_updates": RANGE,
    "get_sleep": RANGE,
    "get_location": {"time": "2026-06-01T00:00:00Z"},
    "get_calendar_events": RANGE,
    "list_files": {},
    "read_file": {"path": "/notes.md"},
    "open_file_manager": {},
}


async def test_every_tool_taking_a_user_id_is_covered():
    listed = await tools_mcp.list_tools()
    assert set(READS) == {t.name for t in listed if "fulcra_userid" in t.parameters["properties"]}


@pytest.mark.parametrize("tool", READS)
async def test_read_by_handle_requests_the_users_id(server, tool):
    await call(tool, fulcra_userid="@Alice", **READS[tool])

    assert server.lookups == [{"fulcra_userids": [], "handles": ["alice"]}]
    assert server.requests, "nothing was requested"
    for request in server.requests:
        sent = str(request.url) + request.content.decode()
        assert "lice" not in sent
    assert ALICE in str(server.requests[0].url) + server.requests[0].content.decode()


@pytest.mark.parametrize("tool", READS)
async def test_read_by_user_id_looks_nobody_up(server, tool):
    await call(tool, fulcra_userid=ALICE, **READS[tool])
    assert server.lookups == []
    assert server.requests


@pytest.mark.parametrize("tool", READS)
async def test_read_with_an_unknown_handle_reads_nothing(server, tool):
    text = await call(tool, fulcra_userid="alcie", **READS[tool])
    assert text.startswith("No Fulcra user has the handle 'alcie'.")
    assert server.requests == []


@pytest.mark.parametrize("given", [{}, {"fulcra_userid": ""}])
async def test_without_a_user_it_reads_the_users_own(server, given):
    await call("list_files", **given)
    assert server.lookups == []
    assert "fulcra_userid" not in str(server.requests[0].url)


async def test_shared_file_resource_by_handle(server):
    """The file manager panel downloads with the owner its tool was given."""
    server.answers["/input/v1/file_upload"] = httpx.Response(
        200, json={"files": [{"id": "f1", "name": "notes.md", "size": 2}]})
    async with Client(tools_mcp) as client:
        with pytest.raises(Exception, match="No Fulcra user has the handle 'alcie'"):
            await client.read_resource("fulcra://users/alcie/files/notes.md")
        assert server.requests == []
        try:
            await client.read_resource("fulcra://users/alice/files/notes.md")
        except Exception:
            pass  # the download itself isn't faked; its owner is what matters
    assert ALICE in str(server.requests[0].url)
    assert not any("alice" in str(r.url) for r in server.requests)


# --- looking someone up -----------------------------------------------------


@pytest.mark.parametrize("user, lookup", [
    ("@Alice", {"fulcra_userids": [], "handles": ["alice"]}),
    (ALICE, {"fulcra_userids": [ALICE], "handles": []}),
])
async def test_get_user_info_of_someone_else(server, user, lookup):
    text = await call("get_user_info", user=user)

    assert json.loads(text.removeprefix("User: ")) == {"fulcra_userid": ALICE, "handle": "alice"}
    assert server.lookups == [lookup]
    assert server.requests == []


async def test_get_user_info_of_nobody(server):
    assert "No Fulcra user found for 'alcie'" in await call("get_user_info", user="alcie")
    assert server.requests == []


@pytest.mark.parametrize("given", [{}, {"user": ""}])
async def test_get_user_info_without_a_user_is_the_users_own(server, given):
    server.answers["/user/v1alpha1/info"] = httpx.Response(
        200, json={"userid": BOB, "handle": "bob", "tier": "x"})

    text = await call("get_user_info", **given)

    assert json.loads(text.removeprefix("User information: ")) == {"userid": BOB, "handle": "bob"}
    assert server.lookups == []


# --- your own handle --------------------------------------------------------


@pytest.mark.parametrize("given, sent", [
    ({"handle": "greg"}, "greg"),
    ({"remove_handle": True}, None),
    # As typed, for the API to refuse, rather than claiming another name.
    ({"handle": "@Greg"}, "@Greg"),
])
async def test_update_profile(server, given, sent):
    server.answers["/user/v1/profile"] = httpx.Response(
        200, json={"fulcra_userid": BOB, "handle": sent})

    text = await call("update_profile", **given)

    [request] = server.requests
    assert json.loads(request.content) == {"handle": sent}
    assert json.loads(text.removeprefix("Updated profile: ")) == {"fulcra_userid": BOB, "handle": sent}


@pytest.mark.parametrize("given", [
    {}, {"handle": ""}, {"handle": "greg", "remove_handle": True},
])
async def test_update_profile_needs_exactly_one_change(server, given):
    assert "Nothing was changed" in await call("update_profile", **given)
    assert server.requests == []


@pytest.mark.parametrize("status, detail, message", [
    (409, "conflict", "The handle 'greg' is already taken. Nothing was changed."),
    (422, "too short", "'greg' isn't a valid handle: too short. Nothing was changed."),
    (500, "boom", "HTTP 500"),
])
async def test_update_profile_refused(server, status, detail, message):
    server.answers["/user/v1/profile"] = httpx.Response(status, json={"detail": detail})
    assert message in await call("update_profile", handle="greg")


async def test_update_profile_is_not_served_to_openai():
    from fulcra_mcp.servers import all_servers

    servers = all_servers()
    for name, server in servers.items():
        async with Client(server) as client:
            listed = {t.name for t in await client.list_tools()}
        assert ("update_profile" in listed) == (name != "openai"), name
