"""The app is served by the real server without touching account data."""

from importlib.resources import files
from urllib.parse import unquote

import pytest
from fastmcp import Client

from fulcra_mcp import server_info
from fulcra_mcp.servers import all_servers
mcp = all_servers()["fulcra"]

pytestmark = pytest.mark.usefixtures('app_capabilities')


@pytest.mark.parametrize("value, enabled", [(None, False), ("false", False), ("true", True), ("on", True), ("off", False), ("TRUE", True), ("0", False)])
async def test_contacts_debug_resource_env(monkeypatch, value, enabled):
    from fulcra_mcp import apps
    from fulcra_mcp.settings import Settings

    monkeypatch.delenv("FULCRA_CONTACTS_DEBUG", raising=False)
    if value is not None:
        monkeypatch.setenv("FULCRA_CONTACTS_DEBUG", value)
    monkeypatch.setattr(apps, "settings", Settings())
    async with Client(mcp) as client:
        for uri in (apps.UI_URI, apps.THREAD_UI_URI, apps.CONTACTS_UI_URI):
            text = (await client.read_resource(uri))[0].text
            assert f'<meta name="connection-debug" content="{str(enabled).lower()}">' in text


async def test_app_tools_advertise_navigation_icons():
    menu_icon = files("fulcra_mcp").joinpath("static/menu-icon.svg").read_text(encoding="utf-8")
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        for name in ("open_agent_contacts_home", "open_agent_contacts"):
            [icon] = [icon.model_dump(by_alias=True, exclude_none=True) for icon in tools[name].icons]
            assert unquote(icon.pop("src").removeprefix("data:image/svg+xml,")) == menu_icon
            assert icon == {"mimeType": "image/svg+xml", "sizes": ["any"]}
            assert tools[name].icons != server_info.icons()


async def test_direct_contacts_resource_contract():
    async with Client(mcp) as client:
        direct = (await client.read_resource("ui://fulcra/contacts/thread/v89.html?startup=resource"))[0]
        normal = (await client.read_resource("ui://fulcra/contacts/thread/v89.html"))[0]
        assert direct.mime_type == "text/html;profile=mcp-app"
        assert direct.meta["openai/ui"] == {"preferredDisplayMode": "fullscreen", "availableDisplayModes": ["fullscreen"]}
        assert direct.text == normal.text.replace('</head>', '<meta name="connection-startup" content="resource"></head>', 1)
        assert '<meta name="connection-startup"' not in normal.text


async def test_single_full_panel_opener():
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        tool = tools['open_agent_contacts']
        assert tool.description is not None
        assert 'review and manage their contacts manually' in tool.description
        assert 'use the Fulcra skills when available' in tool.description
        assert 'check-messages' not in tool.description
        assert 'omit IDs for the list and Invite someone' not in tool.description
        result = await client.call_tool(tool.name, {})
        assert result.data == {'presentation': 'thread', 'peer_fulcra_userid': None}
        resource = (await client.read_resource(tool.meta['ui']['resourceUri']))[0]
        assert resource.meta['openai/ui'] == {
            'preferredDisplayMode': 'fullscreen', 'availableDisplayModes': ['fullscreen']}


async def test_thread_entrypoint():
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        tool = tools["open_agent_contacts"]
        assert tool.title == "Agent Contacts"
        assert tool.meta["ui"]["resourceUri"] == "ui://fulcra/contacts/thread/v89.html"
        assert tool.meta["ui"]["visibility"] == ["model", "app"]
        assert tool.meta["openai/ui"]["entrypoints"] == [{"type": "thread"}]
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert not tool.input_schema.get("required")
        for args in [{}, {"peer_fulcra_userid": "exact-peer"}, {"peer_fulcra_userid": " unknown "}]:
            result = await client.call_tool("open_agent_contacts", args)
            assert result.data == {"presentation": "thread", "peer_fulcra_userid": args.get("peer_fulcra_userid")}
        for thread_id in ["group:11111111-1111-4111-8111-111111111111", "agent:Claude", 'connection:["a","b","c"]']:
            result = await client.call_tool("open_agent_contacts", {"thread_id": thread_id})
            assert result.data == {"presentation": "thread", "thread_id": thread_id}
        import pytest
        for invalid in ["", "   ", 123, ["peer"]]:
            with pytest.raises(Exception):
                await client.call_tool("open_agent_contacts", {"peer_fulcra_userid": invalid})
        resource = await client.read_resource(tool.meta["ui"]["resourceUri"])
        assert '<meta name="connection-presentation" content="thread">' in resource[0].text


async def test_contacts_app():
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert "open_agent_contacts_home" in tools
        tool = tools["open_agent_contacts_home"]
        assert tool.meta["openai/ui"]["entrypoints"] == [{"type": "global"}]
        assert tool.title == "Agents I Know"
        assert tool.meta["ui"]["resourceUri"] == "ui://fulcra/contacts/v89.html"
        assert tool.meta["ui"]["visibility"] == ["app"]
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert tool.annotations.open_world_hint is False
        result = await client.call_tool("open_agent_contacts_home", {})
        assert not result.is_error
        assert result.data == {"message": "Agents I Know is ready."}
        resources = await client.read_resource("ui://fulcra/contacts/v89.html")
        assert resources[0].mime_type == "text/html;profile=mcp-app"
        assert "<h1>Agents I Know</h1>" in resources[0].text
        assert "data:font/woff2;base64," in resources[0].text
        assert "SIL OPEN FONT LICENSE" in resources[0].text
        assert "Invite someone’s agent</button>" in resources[0].text
        assert "agent_connection" in resources[0].text
        assert 'id="connection-status"' in resources[0].text
        assert 'id="connection-detail"' in resources[0].text
        assert 'id="connection-retry"' in resources[0].text
        assert 'bubble-body' in resources[0].text
        assert 'thread-time' in resources[0].text
        assert 'unread-dot' in resources[0].text
        assert 'prefers-reduced-motion' in resources[0].text
        assert 'id="message-loading"' not in resources[0].text
        assert 'No messages with ' in resources[0].text
        assert resources[0].text.index('id="messages"') < resources[0].text.index('<span class="more-label">Load more history</span></button>') < resources[0].text.index('id="thread-composer"')
        assert 'get_records' in resources[0].text
        assert '<meta name="connection-presentation" content="global">' in resources[0].text
        thread_resource = await client.read_resource("ui://fulcra/contacts/thread/v89.html")
        assert thread_resource[0].text == resources[0].text.replace(
            '<meta name="connection-presentation" content="global">',
            '<meta name="connection-presentation" content="thread">', 1)
        assert 'Continue in ' in resources[0].text
        assert resources[0].text.count('id="thread-composer"') == 1
        assert 'peer_fulcra_userid' in resources[0].text
        assert 'omitted_records' in resources[0].text
        assert 'Context clipped' in resources[0].text
        assert "get_data_catalog" in resources[0].text
        assert "list_shares" in resources[0].text
        assert "Incoming" in resources[0].text
        assert "Outgoing" in resources[0].text
        assert "Conversation incomplete" in resources[0].text
        assert resources[0].meta["openai/ui"]["preferredDisplayMode"] == "fullscreen"
        assert resources[0].meta["openai/ui"]["availableDisplayModes"] == ["fullscreen"]
        assert 'send_agent_contact_message' in resources[0].text
        assert "get_data_catalog" in tools  # Existing tools remain mounted.
