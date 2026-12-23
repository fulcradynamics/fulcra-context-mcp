"""Regression coverage for invitation matching and private covering grants."""
import json
from fulcra_mcp.channel_metadata import parse_metadata
import pytest
from conftest import as_async
from test_agent_invitations import api, handshake, invitations, OWN, PEER, OTHER, OUT, IN, STATE


@pytest.mark.parametrize('kind', ['ack', 'reply', 'message'])
async def test_later_inherited_topics_preserve_first_candidate(api, kind):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    api.rows[(PEER, IN)].append(dict(api.rows[(PEER, IN)][0],
        id=OWN, kind=kind, start_time='2026-10-02T00:00:00Z'))
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    assert (await invitations.match(as_async(api)))['results'] == []
    api.shares.create.assert_called_once()


async def test_consumed_uncertain_attempt_verifies_despite_later_topic(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    share = api.shares.create.side_effect
    def uncertain(**kwargs):
        share(**kwargs)
        raise TimeoutError
    api.shares.create.side_effect = uncertain
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.rows[(PEER, IN)].append(dict(api.rows[(PEER, IN)][0],
        id=OWN, kind='reply', start_time='2026-10-02T00:00:00Z'))
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    assert (await invitations.match(as_async(api)))['results'] == []
    api.shares.create.assert_called_once()


async def test_completed_invitation_leaves_later_lifecycle_to_discovery(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    assert parse_metadata(api.catalog_rows[0]['description'])['invitation']['state'] == 'completed'
    api.shares.list_outgoing.return_value[0]['permissions'].append({'allowed_fulcra_userid': OTHER})
    api.shares.list_incoming.side_effect = AssertionError('Completed invitations need no history scan')
    assert await invitations.match(as_async(api)) == {'results': []}
    api.shares.list_outgoing.return_value = []
    assert await invitations.match(as_async(api)) == {'results': []}
    api.shares.create.assert_called_once()


async def test_completion_save_failure_retains_consumed_no_retry_state(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    update = api.data_types.update.side_effect
    def fail_completion(base, id, body):
        if parse_metadata(body['description'])['invitation']['state'] == 'completed':
            raise TimeoutError
        update(base, id, body)
    api.data_types.update.side_effect = fail_completion
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    assert parse_metadata(api.catalog_rows[0]['description'])['invitation']['state'] == 'consumed'
    api.shares.list_outgoing.return_value = []
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.shares.create.assert_called_once()


async def test_uncertain_attempt_does_not_accept_expanded_audience(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    share = api.shares.create.side_effect
    def uncertain(**kwargs):
        share(**kwargs)
        raise TimeoutError
    api.shares.create.side_effect = uncertain
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.shares.list_outgoing.return_value[0]['permissions'].append({'allowed_fulcra_userid': OTHER})
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    assert parse_metadata(api.catalog_rows[0]['description'])['invitation']['state'] == 'consumed'
    api.shares.create.assert_called_once()


@pytest.mark.parametrize('grant', [
    {'share_all_data': True}, {'data_types': ['Event']},
    {'data_types': ['Event/*']}, {'data_types': ['*']}, {'data_types': [STATE]},
])
async def test_only_targeted_state_shares_stop_invitation_work(api, monkeypatch, grant):
    from fastmcp import Client
    from fulcra_mcp import tools
    from fulcra_mcp.servers import all_servers
    mcp = all_servers()["fulcra"]
    await invitations.prepare(as_async(api), OUT)
    api.shares.create.side_effect = None
    api.shares.create.return_value = {}
    monkeypatch.setattr(tools, 'get_fulcra_object', lambda: api)
    async with Client(mcp) as client:
        result = await client.call_tool('create_share', {'name': 'mine', 'with_user_ids': [PEER], **grant})
    assert result.content[0].text.startswith('Created share')
    api.shares.create.assert_called_once()
    api.shares.list_outgoing.return_value.append({'share_all_data': 'share_all_data' in grant,
                                            'fulcra_data_types': grant.get('data_types', [])})
    assert (await invitations.prepare(as_async(api), OUT))['status'] == 'prepared'


@pytest.mark.parametrize('grant', [{'data_types': [OUT]}, {'file_paths': ['/shared/']}])
async def test_public_unrelated_narrow_shares_remain_allowed(api, monkeypatch, grant):
    from fastmcp import Client
    from fulcra_mcp import tools
    from fulcra_mcp.servers import all_servers
    mcp = all_servers()["fulcra"]
    await invitations.prepare(as_async(api), OUT)
    api.catalog_rows.append(dict(api.catalog_rows[-1], id=STATE[:-1] + '8', name='Fulcra Contact Preferences'))
    api.shares.create.side_effect = None
    api.shares.create.return_value = {}
    monkeypatch.setattr(tools, 'get_fulcra_object', lambda: api)
    async with Client(mcp) as client:
        result = await client.call_tool('create_share', {'name': 'narrow test', 'with_user_ids': [PEER], **grant})
    assert 'Created share' in result.content[0].text
    api.shares.create.assert_called_once()
