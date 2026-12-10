"""Webhook tools exercise the real MCP call path with an offline API transport."""
import datetime
from email.message import Message
import io
import json
import urllib.error
import urllib.request

import pytest
from fastmcp import Client

from fulcra_mcp.servers.fulcra import create_server
from fulcra_mcp.servers.claude import create_server as create_claude_server
from fulcra_mcp.servers.hermes import create_server as create_hermes_server
from fulcra_mcp.servers.openai import create_server as create_openai_server

from conftest import http_error

WEBHOOK_ID = '11111111-1111-4111-8111-111111111111'
NAMES = {'list_webhooks', 'get_webhook_events', 'create_webhook',
         'update_webhook', 'rotate_webhook_secret', 'delete_webhook'}
CREATE = {'url': 'https://example.com/events', 'event': 'record.write'}


@pytest.mark.parametrize('factory', [create_server, create_claude_server, create_hermes_server])
async def test_tools_discovered_with_only_approved_inputs(factory):
    async with Client(factory()) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert NAMES <= tools.keys()
    assert 'get_webhook' not in tools
    assert set(tools['create_webhook'].input_schema['properties']) == {'url', 'event', 'arguments', 'secret'}
    assert set(tools['update_webhook'].input_schema['properties']) == {'webhook_id', 'secret'}
    for name in ('rotate_webhook_secret', 'delete_webhook'):
        assert set(tools[name].input_schema['properties']) == {'webhook_id'}
    for name in NAMES:
        schema = tools[name].input_schema
        assert not {'expires_at', 'delivery_format'} & schema.get('properties', {}).keys()
        for prop in schema.get('properties', {}).values():
            assert prop.get('description')
        hints = tools[name].annotations
        read = name in {'list_webhooks', 'get_webhook_events'}
        assert hints.read_only_hint is read
        assert hints.destructive_hint is not read
        assert hints.open_world_hint is (name == 'create_webhook')


@pytest.mark.parametrize('path', ['/mcp', '/claude/mcp', '/hermes/mcp', '/openai/mcp'])
async def test_hosted_webhook_calls_require_auth(path):
    import httpx
    from fulcra_mcp.http_server.asgi import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
        response = await client.post(path, json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'create_webhook', 'arguments': CREATE},
        })
    assert response.status_code == 401


@pytest.mark.parametrize('name,args', [
    ('list_webhooks', {}), ('get_webhook_events', {}),
    ('create_webhook', CREATE),
    ('update_webhook', {'webhook_id': WEBHOOK_ID, 'secret': 's' * 24}),
    ('rotate_webhook_secret', {'webhook_id': WEBHOOK_ID}),
    ('delete_webhook', {'webhook_id': WEBHOOK_ID}),
])
async def test_openai_webhook_calls_are_excluded(fake_fulcra, name, args):
    async with Client(create_openai_server()) as client:
        assert not NAMES & {tool.name for tool in await client.list_tools()}
        result = await client.call_tool(name, args, raise_on_error=False)
    assert result.is_error
    assert 'Unknown tool' in result.content[0].text
    fake_fulcra.fulcra_api.assert_not_called()


@pytest.mark.parametrize('tool,path', [
    ('list_webhooks', '/input/v1/webhook'),
    ('get_webhook_events', '/input/v1/webhook/events'),
])
async def test_list_and_event_schemas_pass_through(call, fake_fulcra, tool, path):
    payload = [{'event': 'record.write', 'arguments': {'type': 'object', 'properties': {'data_types': {'type': 'array'}}}}]
    fake_fulcra.fulcra_api.return_value = json.dumps(payload).encode()
    assert json.loads(await call(tool)) == payload
    fake_fulcra.fulcra_api.assert_called_once_with(path, method='GET', data=None)


@pytest.mark.parametrize('secret', [None, 's' * 24])
async def test_create_returns_effective_secret(call, fake_fulcra, secret):
    fake_fulcra.fulcra_api.return_value = b'{"id":"subscription"}'
    filters = {'fulcra_userid': WEBHOOK_ID, 'data_types': ['Event/example']}
    args = {**CREATE, 'arguments': filters}
    if secret is not None:
        args['secret'] = secret
    result = json.loads(await call('create_webhook', args))
    assert result['id'] == 'subscription'
    assert 24 <= len(result['secret']) <= 256
    if secret is not None:
        assert result['secret'] == secret
    fake_fulcra.fulcra_api.assert_called_once_with('/input/v1/webhook', method='POST', data={**CREATE, 'arguments': filters, 'secret': result['secret']})


async def test_create_defaults_and_fresh_secrets(call, fake_fulcra):
    fake_fulcra.fulcra_api.return_value = b'{"id":"subscription"}'
    first = json.loads(await call('create_webhook', CREATE))
    second = json.loads(await call('create_webhook', CREATE))
    assert first['secret'] != second['secret']
    assert fake_fulcra.fulcra_api.call_args.kwargs['data'] == {**CREATE, 'secret': second['secret']}


async def test_explicit_update_changes_only_secret(call, fake_fulcra):
    fake_fulcra.fulcra_api.return_value = b'{"id":"subscription"}'
    result = json.loads(await call('update_webhook', {'webhook_id': WEBHOOK_ID, 'secret': 's' * 24}))
    assert result == {'id': 'subscription'}
    fake_fulcra.fulcra_api.assert_called_once_with(f'/input/v1/webhook/{WEBHOOK_ID}', method='PATCH', data={'secret': 's' * 24})


async def test_rotation_changes_only_secret_and_returns_it(call, fake_fulcra):
    fake_fulcra.fulcra_api.return_value = b'{"id":"subscription","delivery_format":"mcp"}'
    result = json.loads(await call('rotate_webhook_secret', {'webhook_id': WEBHOOK_ID}))
    assert result['id'] == 'subscription'
    assert result['delivery_format'] == 'mcp'
    assert 24 <= len(result['secret']) <= 256
    fake_fulcra.fulcra_api.assert_called_once_with(f'/input/v1/webhook/{WEBHOOK_ID}', method='PATCH', data={'secret': result['secret']})
    again = json.loads(await call('rotate_webhook_secret', {'webhook_id': WEBHOOK_ID}))
    assert result['secret'] != again['secret']


async def test_delete_accepts_empty_204_body(call, fake_fulcra):
    fake_fulcra.fulcra_api.return_value = b''
    result = json.loads(await call('delete_webhook', {'webhook_id': WEBHOOK_ID}))
    assert result == {'id': WEBHOOK_ID, 'deleted': True}
    fake_fulcra.fulcra_api.assert_called_once_with(f'/input/v1/webhook/{WEBHOOK_ID}', method='DELETE')


@pytest.mark.parametrize('tool,args', [
    ('list_webhooks', {}), ('get_webhook_events', {}), ('create_webhook', CREATE),
    ('update_webhook', {'webhook_id': WEBHOOK_ID, 'secret': 's' * 24}),
    ('rotate_webhook_secret', {'webhook_id': WEBHOOK_ID}),
    ('delete_webhook', {'webhook_id': WEBHOOK_ID}),
])
async def test_api_validation_detail_reaches_agent(call, fake_fulcra, tool, args):
    detail = "invalid arguments for record.write: data_types is required for another user's records"
    fake_fulcra.fulcra_api.side_effect = http_error(422, json.dumps({'detail': detail}).encode())
    result = await call(tool, args)
    assert 'HTTP 422' in result
    assert detail in result


@pytest.mark.parametrize('tool,args', [
    ('create_webhook', CREATE), ('rotate_webhook_secret', {'webhook_id': WEBHOOK_ID}),
])
async def test_failed_write_does_not_return_generated_secret(call, fake_fulcra, tool, args):
    fake_fulcra.fulcra_api.side_effect = http_error(500, b'{"detail":"Update failed"}')
    result = await call(tool, args)
    sent = fake_fulcra.fulcra_api.call_args.kwargs['data']['secret']
    assert 'HTTP 500' in result
    assert sent not in result


@pytest.mark.parametrize('tool,args,method', [
    ('create_webhook', CREATE, 'POST'),
    ('update_webhook', {'webhook_id': WEBHOOK_ID, 'secret': 's' * 24}, 'PATCH'),
    ('rotate_webhook_secret', {'webhook_id': WEBHOOK_ID}, 'PATCH'),
])
async def test_sdk_follows_303_after_write(call, monkeypatch, tool, args, method):
    from fulcra_api.core import FulcraAPI
    from fulcra_api.credentials import FulcraCredentials
    from fulcra_mcp import tools

    api = FulcraAPI(credentials=FulcraCredentials(
        access_token='offline-token',
        access_token_expiration=datetime.datetime.now() + datetime.timedelta(hours=1),
    ))
    monkeypatch.setattr(tools, 'get_fulcra_object', lambda: api)
    requests = []

    def urlopen(request):
        requests.append(request)
        if len(requests) == 1:
            headers = Message()
            headers['Location'] = f'/input/v1/webhook/{WEBHOOK_ID}'
            raise urllib.error.HTTPError(request.full_url, 303, 'See Other', headers, io.BytesIO())
        return io.BytesIO(json.dumps({'id': WEBHOOK_ID}).encode())

    monkeypatch.setattr(urllib.request, 'urlopen', urlopen)
    result = json.loads(await call(tool, args))
    assert result['id'] == WEBHOOK_ID
    assert [request.method for request in requests] == [method, 'GET']
    assert requests[1].full_url.endswith(f'/input/v1/webhook/{WEBHOOK_ID}')
    assert requests[1].get_header('Authorization') == 'Bearer offline-token'
    sent = json.loads(requests[0].data)
    if tool != 'update_webhook':
        assert result['secret'] == sent['secret']
    else:
        assert 'secret' not in result
    assert not {'delivery_format', 'expires_at'} & sent.keys()


@pytest.mark.parametrize('code', [401, 403])
async def test_api_auth_errors_are_actionable(call, fake_fulcra, code):
    fake_fulcra.fulcra_api.side_effect = http_error(code, b'{"detail":"Not authorized"}')
    result = await call('list_webhooks')
    assert f'HTTP {code}' in result
    assert 're-authenticate' in result


@pytest.mark.parametrize('tool,args', [
    ('create_webhook', {**CREATE, 'secret': 'short'}),
    ('update_webhook', {'webhook_id': WEBHOOK_ID, 'secret': 's' * 257}),
    ('update_webhook', {'webhook_id': WEBHOOK_ID}),
    ('create_webhook', {**CREATE, 'arguments': []}),
    ('delete_webhook', {'webhook_id': '../file_upload'}),
])
async def test_invalid_inputs_never_reach_api(client, fake_fulcra, tool, args):
    result = await client.call_tool(tool, args, raise_on_error=False)
    assert result.is_error
    fake_fulcra.fulcra_api.assert_not_called()
