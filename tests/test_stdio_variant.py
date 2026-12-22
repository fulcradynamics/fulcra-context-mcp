import json
import os
import sys
from unittest.mock import Mock

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import pytest
from pydantic import ValidationError

from fulcra_mcp import main
from fulcra_mcp.settings import Settings


@pytest.mark.parametrize('variant,server', [
    ('fulcra', 'fulcra'), ('standard', 'fulcra'), ('openai', 'openai'),
    ('claude', 'claude'), ('hermes', 'hermes'),
])
def test_stdio_selects_variant(monkeypatch, variant, server):
    monkeypatch.setenv('FULCRA_MCP_VARIANT', variant)
    monkeypatch.setattr(main, 'settings', Settings())
    runners = {}
    monkeypatch.setattr(main, 'create_server', lambda name: runners.setdefault(name, Mock()))
    main.main()
    assert list(runners) == [server]
    runners[server].run.assert_called_once_with()


def test_fulcra_default_and_invalid_variant(monkeypatch):
    monkeypatch.delenv('FULCRA_MCP_VARIANT', raising=False)
    assert Settings().fulcra_mcp_variant == 'fulcra'
    monkeypatch.setenv('FULCRA_MCP_VARIANT', 'unknown')
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize('variant', ['fulcra', 'openai', 'claude'])
async def test_variant_over_stdio(variant, tmp_path):
    # Only the backend is synthetic; exercise the real entrypoint and JSON wire.
    script = """
from unittest.mock import AsyncMock, Mock
from fulcra_mcp import credentials, main, tools
api = Mock()
api.user.info.return_value = {'test_account': 'stdio'}
credentials._stdio_fulcra = lambda: api
async_api = Mock()
async_api.user.info = AsyncMock(return_value={'test_account': 'stdio'})
async def get_async_fulcra_object():
    return async_api
tools.get_async_fulcra_object = get_async_fulcra_object
main.main()
"""
    params = StdioServerParameters(
        command=sys.executable, args=['-c', script],
        env={**os.environ, 'FULCRA_ENVIRONMENT': 'stdio',
             'FULCRA_MCP_VARIANT': variant, 'HOME': str(tmp_path),
             'XDG_CONFIG_HOME': str(tmp_path)},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert 'get_user_info' in tools
            assert ('get_location' in tools) == (variant == 'fulcra')
            resources = (await session.list_resources()).resources
            contacts = next(r for r in resources if '/contacts/' in str(r.uri))
            result = await session.read_resource(contacts.uri)
            assert '<html' in result.contents[0].text.lower()
            account = await session.call_tool('get_user_info', {})
            assert not account.is_error
            assert json.loads(account.content[0].text.removeprefix('User information: ')) == {'test_account': 'stdio'}


def test_stdio_entrypoint_refuses_a_hosted_environment(monkeypatch):
    monkeypatch.setattr(main, 'settings', Settings(fulcra_environment='production'))
    create = Mock()
    monkeypatch.setattr(main, 'create_server', create)
    with pytest.raises(SystemExit, match='fulcra_mcp.http_server'):
        main.main()
    create.assert_not_called()


def test_http_entrypoint_refuses_stdio(monkeypatch):
    from fulcra_mcp.http_server import __main__ as http_main
    from fulcra_mcp.http_server import app as http_app

    monkeypatch.setattr(http_main, 'settings', Settings(fulcra_environment='stdio'))
    run = Mock()
    monkeypatch.setattr(http_app.uvicorn, 'run', run)
    with pytest.raises(SystemExit, match='stdio'):
        http_main.main()
    run.assert_not_called()


@pytest.mark.parametrize('variant', ['fulcra', 'openai', 'claude'])
def test_http_keeps_all_routes(monkeypatch, tmp_path, variant):
    from fulcra_mcp.http_server import __main__ as http_main
    from fulcra_mcp.http_server import app as http_app
    from fulcra_mcp.http_server.asgi import app

    hosted = Settings(
        fulcra_environment='production', fulcra_mcp_variant=variant,
        state_path=tmp_path, port=4499,
    )
    monkeypatch.setattr(http_main, 'settings', hosted)
    monkeypatch.setattr(http_app, 'settings', hosted)
    run = Mock()
    monkeypatch.setattr(http_app.uvicorn, 'run', run)
    http_main.main()
    assert run.call_args.args == (app,)
    assert {'/mcp', '/openai/mcp', '/claude/mcp', '/hermes/mcp'} <= {
        getattr(route, 'path', None) for route in app.routes
    }
