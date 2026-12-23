"""Channels are identified by ownership, schema and grants, not display text."""
import json

import pytest
from conftest import as_async

from test_direct_connection_send import backend, ARGS
from test_agent_invitations import api, OWN, PEER, OUT, IN, handshake
from fulcra_mcp import agent_invitations as invitations
from fulcra_mcp.mentions import _thread_labels
from fulcra_api import connections


@pytest.mark.parametrize('description', ['', 'My project messages', None,
    '[agent_connection: invalid]',
    '[agent_connection: {"version":1,"peers":[{"fulcra_userid":"00000000-0000-4000-8000-000000000099","data_type":"Event/00000000-0000-4000-8000-000000000099"}]}'])
async def test_send_selected_unmarked_channel(call, backend, description):
    fake, _ = backend
    fake.catalog.resolve.return_value[0]['description'] = description
    fake.shares.list_outgoing.return_value[0]['datashare_name'] = 'Project'
    result = json.loads(await call('send_agent_message', dict(
        connection=ARGS['outbox'], sender=ARGS['sender'], body=ARGS['body'], record_id=ARGS['mid'])))
    assert result['status'] == 'posted'


def test_discover_schema_compatible_unmarked_channel():
    entry = dict(id=IN, fulcra_userid=PEER, description='Project messages',
                 fields=connections.CHANNEL_FIELDS['properties'],
                 required_fields=connections.CHANNEL_FIELDS['required'])
    shares = dict(own_fulcra_userid=OWN, outgoing=[], incoming=[dict(
        sharing_fulcra_userid=PEER, grant_type='user', data_types=[IN], datashare_name=None)])
    assert PEER in _thread_labels({'data types usable with: get_records': [entry]}, shares)


async def test_match_unmarked_channel_and_grant(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    api.catalog_rows[1]['description'] = 'Messages for this project'
    api.shares.list_incoming.return_value[1]['datashare_name'] = None
    handshake(api, code)
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'


@pytest.mark.parametrize('failure', [None, 'schema', 'catalog', 'incomplete'])
async def test_unrelated_event_is_skipped_only_after_successful_resolution(api, failure):
    from test_agent_invitations import channel, incoming
    other = 'Event/00000000-0000-4000-8000-000000000030'
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    api.catalog_rows.append(channel(other, PEER))
    api.shares.list_incoming.return_value.append(dict(incoming(channel=other), datashare_name='Workout export'))
    def schema(data_type, *args, **kwargs):
        if data_type == other:
            if failure == 'schema':
                raise OSError('unavailable')
            if failure == 'incomplete':
                return {}
            return {'type': 'object', 'properties': {'note': {'type': 'string'}}}
        return {'type': 'object', **connections.CHANNEL_FIELDS}
    api.catalog.schema.side_effect = schema
    if failure == 'catalog':
        api.catalog_rows.pop()
    result = await invitations.match(as_async(api))
    if failure:
        assert result['status'] == 'unavailable'
        assert result['diagnostic']['stage'] == 'incoming_channel'
        api.shares.create.assert_not_called()
    else:
        assert result['results'][0]['status'] == 'matched'
        assert all(other not in call.args[0] for call in api.records.query.call_args_list)


@pytest.mark.parametrize('original', [
    'Project notes\n[connection_setup_session: "codex://threads/00000000-0000-4000-8000-000000000001"]\n[mesh_identifier: "Alex"]',
    'Agent contact channel\nSetup conversation: "codex://threads/00000000-0000-4000-8000-000000000001"\nContact label: "Alex"',
])
async def test_invitation_lives_on_outbox_and_preserves_other_metadata(api, original):
    api.catalog_rows[0]['description'] = original
    prepared = await invitations.prepare(as_async(api), OUT)
    assert prepared['code'] in api.catalog_rows[0]['description']
    api.create_data_type.assert_not_called()
    from fulcra_mcp.channel_metadata import parse_metadata, write_metadata
    metadata = parse_metadata(api.catalog_rows[0]['description'])
    assert metadata['invitation']['state'] == 'prepared'
    assert write_metadata(api.catalog_rows[0]['description'], None) == original + '\n'
    handshake(api, prepared['code'])
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    metadata = parse_metadata(api.catalog_rows[0]['description'])
    assert metadata['peers'] == [{'fulcra_userid': PEER, 'data_type': IN}]
    assert metadata['invitation']['state'] == 'completed'
    assert 'Connection details: ' in api.catalog_rows[0]['description']
    assert api.catalog_rows[0]['description'].startswith(original + '\n')
    assert api.catalog_rows[1]['description'] == 'connect-our-agents channel'


async def test_explicit_association_needs_no_invitation_or_peer_metadata(api):
    from fulcra_mcp.channel_metadata import save_peer, parse_metadata
    api.catalog_rows[1]['description'] = '[agent_connection: invalid stale metadata]'
    api.catalog_rows[1]['fields'] = {'custom_note': {'type': 'string'}}
    api.catalog_rows[1]['required_fields'] = ['custom_note']
    api.catalog.schema.side_effect = AssertionError('Explicit pairing needs no protocol schema')
    await save_peer(as_async(api), OWN, OUT, PEER, IN)
    assert parse_metadata(api.catalog_rows[0]['description'])['peers'] == [
        {'fulcra_userid': PEER, 'data_type': IN}]
    api.shares.create.assert_not_called()
    api.create_data_type.assert_not_called()
    api.catalog.schema.assert_not_called()


async def test_metadata_save_requires_readback(api):
    api.data_types.update.side_effect = lambda *args: None
    with pytest.raises(ValueError, match='verified'):
        await invitations.prepare(as_async(api), OUT)


async def test_open_template_cannot_be_selected_for_send(call, backend):
    fake, _ = backend
    fake.catalog.resolve.return_value[0]['description'] = '[agent_connection: {"version":1,"invitation":{"prefix":"open_invitation","state":"prepared","code":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","responses":{}}}]'
    result = json.loads(await call('send_agent_message', dict(
        connection=ARGS['outbox'], sender=ARGS['sender'], body=ARGS['body'], record_id=ARGS['mid'])))
    assert result['status'] == 'rejected'
    fake.records.upload.assert_not_called()


async def test_multiple_peers_and_unrelated_metadata_survive_matching(api):
    from fulcra_mcp.channel_metadata import parse_metadata, write_metadata, save_peer
    from test_agent_invitations import OTHER, channel
    existing = {'version': 1, 'peers': [{'fulcra_userid': OTHER, 'data_type': IN}], 'extension': {'keep': True}}
    api.catalog_rows[0]['description'] = write_metadata('Notes\n[mesh_identifier: "Alex"]', existing)
    api.catalog_rows.append(channel(IN, OTHER))
    await save_peer(as_async(api), OWN, OUT, PEER, IN)
    await save_peer(as_async(api), OWN, OUT, PEER, IN)
    value = parse_metadata(api.catalog_rows[0]['description'])
    assert value['peers'] == existing['peers'] + [{'fulcra_userid': PEER, 'data_type': IN}]
    assert value['extension'] == {'keep': True}
    assert api.catalog_rows[0]['description'].startswith('Notes\n[mesh_identifier: "Alex"]\nConnection details: ')


async def test_preparing_another_outbox_does_not_rewrite_completed_decisions(api):
    from fulcra_mcp.channel_metadata import parse_metadata, write_metadata
    from test_agent_invitations import channel
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    metadata = parse_metadata(api.catalog_rows[0]['description'])
    metadata['peers'] = []  # A subsequent explicitly edited decision.
    api.catalog_rows[0]['description'] = write_metadata(api.catalog_rows[0]['description'], metadata)
    before = api.catalog_rows[0]['description']
    second = OUT[:-1] + '1'
    api.catalog_rows.append(channel(second, OWN))
    api.data_types.update.reset_mock()
    await invitations.prepare(as_async(api), second)
    assert api.catalog_rows[0]['description'] == before
    assert api.data_types.update.call_count == 1
