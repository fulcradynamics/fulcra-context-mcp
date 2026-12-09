"""Record delivery through MCP discovery and calls, without network writes."""
import pytest

from test_connection_tools import CHANNEL, MESSAGE, _own_channel


async def test_single_v1_record_defaults_to_immediate(call, fake_fulcra):
    _own_channel(fake_fulcra)
    text = await call('record_data', {'data_type': CHANNEL, 'fields': MESSAGE})
    assert 'upload ID up-1' in text
    assert fake_fulcra.record_data_type.call_args.kwargs == {'delivery': 'immediate'}


@pytest.mark.parametrize('delivery', ['immediate', 'batch'])
async def test_explicit_delivery(call, fake_fulcra, delivery):
    _own_channel(fake_fulcra)
    text = await call('record_data', {
        'data_type': CHANNEL, 'fields': MESSAGE, 'delivery': delivery,
    })
    assert 'upload ID up-1' in text
    assert fake_fulcra.record_data_type.call_args.kwargs == (
        {'delivery': 'immediate'} if delivery == 'immediate' else {}
    )


@pytest.mark.parametrize('delivery', [None, 'batch'])
async def test_legacy_records_use_batch(call, fake_fulcra, delivery):
    _own_channel(fake_fulcra, type_id='MomentAnnotation', api_version='v1alpha1')
    fake_fulcra.v1_catalog_schema.return_value = {'properties': {'sources': {}, 'note': {}}}
    text = await call('record_data', {
        'data_type': 'MomentAnnotation', 'note': 'hello', 'delivery': delivery,
    })
    assert 'upload ID up-1' in text
    assert fake_fulcra.record_data_type.call_args.kwargs == {}


async def test_legacy_immediate_rejected_before_writes(call, fake_fulcra):
    _own_channel(fake_fulcra, type_id='MomentAnnotation', api_version='v1alpha1')
    text = await call('record_data', {
        'data_type': 'MomentAnnotation', 'note': 'hello', 'tags': ['test'],
        'delivery': 'immediate',
    })
    assert 'Immediate delivery is only supported for v1 data types' in text
    fake_fulcra.record_data_type.assert_not_called()
    fake_fulcra.create_tags.assert_not_called()


async def test_unknown_delivery_rejected(client, fake_fulcra):
    result = await client.call_tool('record_data', {
        'data_type': CHANNEL, 'delivery': 'eventually',
    }, raise_on_error=False)
    assert result.is_error
    fake_fulcra.v1_catalog.assert_not_called()


@pytest.mark.parametrize('endpoint', ['standard', 'openai', 'claude', 'hermes'])
async def test_delivery_discovery_and_sdk_transport(fake_fulcra, monkeypatch, endpoint):
    import datetime
    import io
    import json
    import urllib.parse
    import urllib.request

    from fastmcp import Client
    from fulcra_api.core import FulcraAPI
    from fulcra_api.credentials import FulcraCredentials
    from fulcra_mcp.servers.fulcra import create_server
    from fulcra_mcp.servers.openai import create_server as create_openai_server
    from fulcra_mcp.servers.claude import create_server as create_claude_server
    from fulcra_mcp.servers.hermes import create_server as create_hermes_server

    factories = dict(standard=create_server, openai=create_openai_server,
                     claude=create_claude_server, hermes=create_hermes_server)
    _own_channel(fake_fulcra)
    api = FulcraAPI(credentials=FulcraCredentials(
        access_token='offline-token',
        access_token_expiration=datetime.datetime.now() + datetime.timedelta(hours=1),
    ))
    fake_fulcra.record_data_type.side_effect = api.record_data_type
    requests = []

    def urlopen(request):
        requests.append(request)
        return io.BytesIO(b'{"upload_id":"offline-upload"}')

    monkeypatch.setattr(urllib.request, 'urlopen', urlopen)
    async with Client(factories[endpoint]()) as client:
        tool = next(t for t in await client.list_tools() if t.name == 'record_data')
        prop = tool.input_schema['properties']['delivery']
        assert prop['enum'] == ['immediate', 'batch']
        assert prop['description'] == (
            'Defaults to immediate for v1 records to trigger webhook events.\n'
            'Immediate requires a v1 data type.'
        )
        assert 'delivery' not in tool.input_schema['required']
        for delivery in (None, 'immediate', 'batch'):
            args = {'data_type': CHANNEL, 'fields': MESSAGE}
            if delivery is not None:
                args['delivery'] = delivery
            result = await client.call_tool('record_data', args)
            assert not result.is_error
            request = requests[-1]
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
            assert query == ({'api_version': ['v1']} if delivery == 'batch' else
                             {'api_version': ['v1'], 'delivery': ['immediate']})
            assert request.method == 'POST'
            assert request.get_header('Authorization') == 'Bearer offline-token'
            assert json.loads(request.data)['body'] == MESSAGE['body']
    assert len(requests) == 3
