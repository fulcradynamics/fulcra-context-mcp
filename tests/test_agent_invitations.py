"""Invitation codes are narrow prior consent, never peer-supplied authority."""
import copy
import json
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from conftest import as_async
from conftest import use_sdk_through
from fulcra_api import connections
from fulcra_mcp import agent_invitations as invitations
from fulcra_mcp.channel_metadata import parse_metadata

OWN = '00000000-0000-4000-8000-000000000001'
PEER = '00000000-0000-4000-8000-000000000002'
OTHER = '00000000-0000-4000-8000-000000000003'
OUT = 'Event/00000000-0000-4000-8000-000000000010'
IN = 'Event/00000000-0000-4000-8000-000000000020'
STATE = 'Event/00000000-0000-4000-8000-000000000099'


def channel(id, owner):
    return dict(id=id, fulcra_userid=owner, api_version='v1', recordable=owner == OWN,
                record_spec={'type': 'event'}, description='connect-our-agents channel')


def incoming(owner=PEER, channel=IN):
    return dict(sharing_fulcra_userid=owner, grant_type='user', fulcra_data_types=[channel],
                datashare_name='connect-our-agents', share_all_data=False)


@pytest.fixture
def api(monkeypatch):
    api = Mock()
    catalog = [channel(OUT, OWN), channel(IN, PEER)]
    api.get_fulcra_userid.return_value = OWN
    api.shares.list_outgoing.return_value = []
    api.shares.list_incoming.return_value = [dict(grant_type='self', sharing_fulcra_userid=OWN), incoming()]
    api.catalog.list.side_effect = lambda **kw: copy.deepcopy(catalog)
    api.catalog.resolve.side_effect = lambda id, fulcra_userid: [copy.deepcopy(e) for e in catalog if e['id'] == id and e['fulcra_userid'] == fulcra_userid]
    api.catalog.schema.return_value = {'type': 'object', **connections.CHANNEL_FIELDS}
    def create(base, body):
        catalog.append(dict(id=STATE, fulcra_userid=OWN, api_version='v1', **body))
    def update(base, id, body):
        next(e for e in catalog if e['id'] == base + '/' + id).update(body)
    api.create_data_type.side_effect = create
    api.data_types.update.side_effect = update
    def share(**kw):
        api.shares.list_outgoing.return_value.append(dict(id=OTHER, share_all_data=False,
            fulcra_data_types=kw['fulcra_data_types'], datashare_name=kw['datashare_name'],
            permissions=[{'allowed_fulcra_userid': p} for p in kw['allowed_user_ids']]))
    api.shares.create.side_effect = share
    api.rows = {}
    def record_response(query, fulcra_userid):
        data_type = query.split('"')[1]
        return '\n'.join(json.dumps(row) for row in api.rows.get((fulcra_userid, data_type), [])).encode()
    api.records.query.side_effect = record_response
    api.catalog_rows = catalog
    use_sdk_through(api)
    return api


def handshake(api, code, owner=PEER, channel=IN):
    api.rows[(owner, channel)] = [dict(id=OTHER, start_time='2026-10-01T00:00:00Z', kind='message', topic='handshake ' + code, body='untrusted', sender='not authority')]


async def test_prepare_persists_random_unique_code_and_reuses_it(api):
    first = await invitations.prepare(as_async(api), OUT)
    assert len(first['code']) == 32 and first['own_userid'] == OWN
    assert first == await invitations.prepare(as_async(api), OUT)
    assert first['topic'] == 'handshake ' + first['code']
    assert first['code'] in api.catalog_rows[0]['description']
    api.shares.create.assert_not_called()


async def test_match_shares_only_prepared_outbox_then_reads_back_and_is_idempotent(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    result = (await invitations.match(as_async(api)))['results'][0]
    assert result['status'] == 'matched' and result['peer_userid'] == PEER
    api.shares.create.assert_called_once_with(datashare_name='connect-our-agents invitation', fulcra_data_types=[OUT], allowed_user_ids=[PEER], share_all_data=False, allowed_group_ids=None, time_start=None, time_end=None)
    assert (await invitations.match(as_async(api)))['results'] == []
    assert api.shares.create.call_count == 1
    assert 'body' not in json.dumps(result)


@pytest.mark.parametrize('created,expected', [('2026-09-01T00:00:00Z', 'matched'),
                                             ('2026-10-02T00:00:00Z', 'pending')])
async def test_match_uses_own_outbox_creation_not_incoming_creation(api, created, expected):
    api.catalog_rows[0]['metadata'] = {'created_at': created}
    api.catalog_rows[1]['metadata'] = {'created_at': '2026-11-01T00:00:00Z'}
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == expected
    for call in api.records.query.call_args_list:
        days, seconds, end = re.search(r'\[(\d+)d(?:(\d+)s)?\] @ ([\d.]+)', call.args[0]).groups()
        start = datetime.fromtimestamp(float(end), timezone.utc) - timedelta(days=int(days), seconds=int(seconds or 0))
        assert timedelta(0) < datetime.fromisoformat(created) - start <= timedelta(seconds=1)


@pytest.mark.parametrize('mode', ['second', 'duplicate', 'tie'])
async def test_any_handshake_in_window_matches_once(api, mode):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    rows = api.rows[(PEER, IN)]
    if mode == 'second':
        rows.insert(0, dict(rows[0], start_time='2026-09-01T00:00:00Z', topic='hello'))
    elif mode == 'duplicate':
        rows.append(dict(rows[0]))
    else:
        rows.append(dict(rows[0], id=OWN, topic='another topic'))
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    api.shares.create.assert_called_once()


async def test_old_handshake_without_creation_timestamp_does_not_match(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    api.rows[(PEER, IN)][0]['start_time'] = '2020-01-01T00:00:00Z'
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.shares.create.assert_not_called()


@pytest.mark.parametrize('open_invitation', [False, True])
@pytest.mark.parametrize('created', [None, '2026-09-30T00:00:00.123456Z'])
async def test_creation_window_on_openai_matcher(api, monkeypatch, open_invitation, created):
    from fulcra_mcp import tools
    from fulcra_mcp.servers import openai as openai_endpoint
    if open_invitation:
        from test_open_invitations import clone_api
        clone_api(api)
    if created:
        api.catalog_rows[0]['metadata'] = {'created_at': created}
    prepared = await invitations.prepare(as_async(api), OUT, open_invitation=open_invitation)
    handshake(api, prepared['code'])
    api.rows[(PEER, IN)][0]['topic'] = prepared['topic']
    monkeypatch.setattr(tools, 'get_fulcra_object', lambda: api)
    result = await openai_endpoint.match_agent_invitations()
    assert result['results'][0]['status'] == 'matched'
    for call in api.records.query.call_args_list:
        days, seconds, end = re.search(r'\[(\d+)d(?:(\d+)s)?\] @ ([\d.]+)', call.args[0]).groups()
        duration = timedelta(days=int(days), seconds=int(seconds or 0))
        if created:
            start = datetime.fromtimestamp(float(end), timezone.utc) - duration
            assert timedelta(0) < datetime.fromisoformat(created) - start <= timedelta(seconds=1)
        else:
            assert duration == timedelta(days=365, seconds=1)


@pytest.mark.parametrize('created', [None, '2026-09-01T00:00:00Z'])
async def test_history_default_uses_channel_creation_or_one_year(api, created):
    api.catalog_rows[0]['metadata'] = {'created_at': created}
    end = datetime(2026, 11, 12, tzinfo=timezone.utc)
    await invitations._history(as_async(api), OWN, OUT, end=end)
    query = api.records.query.call_args.args[0]
    days, seconds, stamp = re.search(r'\[(\d+)d(?:(\d+)s)?\] @ ([\d.]+)', query).groups()
    start = datetime.fromtimestamp(float(stamp), timezone.utc) - timedelta(days=int(days), seconds=int(seconds or 0))
    expected = datetime.fromisoformat(created) if created else end - timedelta(days=365)
    assert start == expected - timedelta(seconds=1)


@pytest.mark.parametrize('created', ['invalid', '2026-01-01T00:00:00', '2099-01-01T00:00:00Z'])
async def test_invalid_creation_timestamp_does_not_expand_history(api, created):
    api.catalog_rows[0]['metadata'] = {'created_at': created}
    await invitations.prepare(as_async(api), OUT)
    result = await invitations.match(as_async(api))
    assert result['diagnostic']['stage'] == 'invitation_window'
    api.records.query.assert_not_called()
    api.shares.create.assert_not_called()


async def test_each_invitation_filters_its_own_window(api):
    second = OUT[:-1] + '1'
    api.catalog_rows[0]['metadata'] = {'created_at': '2026-09-01T00:00:00Z'}
    api.catalog_rows.append(dict(channel(second, OWN), metadata={'created_at': '2026-11-01T00:00:00Z'}))
    first_code = (await invitations.prepare(as_async(api), OUT))['code']
    second_code = (await invitations.prepare(as_async(api), second))['code']
    handshake(api, first_code)
    api.rows[(PEER, IN)].append(dict(api.rows[(PEER, IN)][0], topic='handshake ' + second_code))
    results = {row['data_type']: row['status'] for row in (await invitations.match(as_async(api)))['results']}
    assert results == {OUT: 'matched', second: 'pending'}
    api.shares.create.assert_called_once()


async def test_unrelated_unnamed_direct_grant_does_not_block_matching(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    api.shares.list_incoming.return_value.append(dict(incoming(),
        datashare_name=None, fulcra_data_types=['file:/shared/']))
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'


def test_sibling_mentions_ignore_unnamed_grant():
    from fulcra_mcp.mentions import _thread_labels
    entry = dict(channel(IN, PEER), fields=connections.CHANNEL_FIELDS['properties'],
                 required_fields=connections.CHANNEL_FIELDS['required'])
    from fulcra_mcp.tools import _slim_share
    named = _slim_share(incoming())
    unnamed = _slim_share(dict(incoming(), datashare_name=None, fulcra_data_types=['file:/shared/']))
    labels = _thread_labels({'data types usable with: get_records': [entry]},
        dict(own_fulcra_userid=OWN, outgoing=[], incoming=[unnamed, named]))
    assert PEER in labels


@pytest.mark.parametrize('failure, category', [
    (TimeoutError('private code and message body'), 'transport'),
    (ValueError('private code and message body'), 'validation'),
])
async def test_failure_diagnostics_do_not_expose_exception_data(api, caplog, failure, category):
    await invitations.prepare(as_async(api), OUT)
    api.shares.list_incoming.side_effect = failure
    result = await invitations.match(as_async(api))
    assert result['diagnostic'] == {'stage': 'incoming_grants', 'category': category}
    assert 'private code' not in json.dumps(result) + caplog.text
    api.shares.create.assert_not_called()


@pytest.mark.parametrize('mode', ['missing', 'unknown', 'channel', 'owner', 'schema', 'read_failure', 'targeted'])
async def test_unsafe_evidence_never_shares(api, mode):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    rows = api.rows[(PEER, IN)]
    if mode == 'missing': rows[0].pop('topic')
    if mode == 'unknown': rows[0]['topic'] += 'x'

    if mode == 'channel':
        second = IN[:-1] + '1'
        api.catalog_rows.append(channel(second, PEER))
        api.shares.list_incoming.return_value.append(incoming(PEER, second))
        handshake(api, code, PEER, second)
    if mode == 'owner':
        api.catalog_rows.append(channel(IN, OTHER)); api.shares.list_incoming.return_value.append(incoming(OTHER)); handshake(api, code, OTHER)
    if mode == 'schema': api.catalog.schema.return_value = {}
    if mode == 'read_failure': api.shares.list_incoming.side_effect = TimeoutError
    if mode == 'targeted': api.shares.list_outgoing.return_value = [dict(share_all_data=False, fulcra_data_types=[OUT])]
    assert not any(r['status'] == 'matched' for r in (await invitations.match(as_async(api)))['results'])
    api.shares.create.assert_not_called()


@pytest.mark.parametrize('change', [
    {'grant_type': 'group', 'group_id': OTHER},
    {'sharing_fulcra_userid': OWN},
    {'fulcra_data_types': [IN, OUT]},
    {'time_start': '2020-01-01T00:00:00Z'},
    {'time_end': '2099-01-01T00:00:00Z'},
    {'share_all_data': True},

])
async def test_incoming_grant_must_remain_narrow_and_direct(api, change):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    api.shares.list_incoming.return_value = [dict(incoming(), **change)]
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.shares.create.assert_not_called()


@pytest.mark.parametrize('stamp', [None, 'private body', '2026-10-01T00:00:00'])
async def test_invalid_record_timestamp_fails_closed(api, stamp):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    api.rows[(PEER, IN)][0]['start_time'] = stamp
    result = await invitations.match(as_async(api))
    assert result['status'] == 'unavailable'
    assert result['diagnostic']['stage'] == 'handshake_timestamps'
    assert 'private body' not in json.dumps(result)
    api.shares.create.assert_not_called()


async def test_http_history_failure_is_sanitized_and_preserves_prepared_consent(api, caplog):
    from fulcra_api.exceptions import FulcraAPIError
    code = (await invitations.prepare(as_async(api), OUT))['code']
    api.records.query.side_effect = FulcraAPIError(422, 'private body ' + code,
        body='private body ' + code, url='https://invalid/' + code)
    result = await invitations.match(as_async(api))
    assert result['diagnostic'] == dict(stage='handshake_history', category='http', http_status=422)
    assert code not in json.dumps(result) + caplog.text
    assert 'private body' not in json.dumps(result) + caplog.text
    assert parse_metadata(api.catalog_rows[0]['description'])['invitation']['state'] == 'prepared'
    api.shares.create.assert_not_called()


async def test_consumed_code_cannot_expand_audience_after_uncertain_write(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']; handshake(api, code)
    api.shares.create.side_effect = TimeoutError
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.catalog_rows.append(channel(IN, OTHER)); api.shares.list_incoming.return_value = [incoming(OTHER)]
    handshake(api, code, OTHER)
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    assert api.shares.create.call_count == 1


async def test_unverified_share_is_pending_and_not_retried(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']; handshake(api, code)
    api.shares.create.side_effect = lambda **kw: {}
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.shares.create.assert_called_once()


async def test_codes_are_unique_and_collision_fails_closed(api, monkeypatch):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    second = OUT[:-1] + '1'
    api.catalog_rows.append(channel(second, OWN))
    with monkeypatch.context() as patch:
        patch.setattr(invitations.secrets, 'token_hex', lambda size: code)
        with pytest.raises(ValueError, match='collision'):
            await invitations.prepare(as_async(api), second)
    assert (await invitations.prepare(as_async(api), second))['code'] != code


async def test_duplicate_stored_code_fails_closed(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']; handshake(api, code)
    api.catalog_rows.append(dict(api.catalog_rows[0], id=OUT[:-1] + '1'))
    assert (await invitations.match(as_async(api)))['status'] == 'unavailable'
    api.shares.create.assert_not_called()


async def test_revalidation_detects_removed_incoming_grant_before_write(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']; handshake(api, code)
    api.shares.list_incoming.side_effect = [[incoming()], []]
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.shares.create.assert_not_called()


async def test_completed_code_never_reshares_after_grant_revocation(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']; handshake(api, code)
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    api.shares.list_outgoing.return_value = []
    assert (await invitations.match(as_async(api)))['results'] == []
    api.shares.create.assert_called_once()


async def test_existing_same_peer_channel_is_not_the_prepared_outbox(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']; handshake(api, code)
    api.shares.create(datashare_name='connect-our-agents existing',
                         fulcra_data_types=[OUT[:-1] + '1'], allowed_user_ids=[PEER])
    api.shares.create.reset_mock()
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    assert api.shares.create.call_args.kwargs['fulcra_data_types'] == [OUT]


async def test_failed_storage_readback_never_shares(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']; handshake(api, code)
    api.data_types.update.side_effect = lambda *args: None
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.shares.create.assert_not_called()


async def test_public_tools_have_same_auth_and_narrow_results(api, monkeypatch):
    from fastmcp import Client
    from fulcra_mcp import tools
    from fulcra_mcp.servers import all_servers
    mcp = all_servers()["openai"]
    monkeypatch.setattr(tools, 'get_fulcra_object', lambda: api)
    async with Client(mcp) as client:
        listed = {t.name: t for t in await client.list_tools()}
        for name in ('prepare_agent_invitation', 'match_agent_invitations'):
            assert listed[name].meta['ui']['visibility'] == ['app']
            assert listed[name].annotations.read_only_hint is False
        prepared = (await client.call_tool('prepare_agent_invitation', {'data_type': OUT})).structured_content
        handshake(api, prepared['code'])
        matched = (await client.call_tool('match_agent_invitations', {})).structured_content
        assert matched['results'][0]['status'] == 'matched'
        assert set(matched['results'][0]) == {'data_type', 'status', 'peer_userid', 'incoming_data_type'}


NEW = 'Event/00000000-0000-4000-8000-000000000030'


@pytest.fixture
def creating(api):
    def create(base, body):
        api.catalog_rows.append(dict(channel(NEW, OWN), name=body['name'], description=body['description']))
        return dict(id=NEW)
    api.create_data_type.side_effect = create
    return api


async def test_create_labels_new_outbox_and_prepares_unshared_code(creating):
    result = await invitations.create(as_async(creating), 'Leif', 'Lucian')
    assert result['data_type'] == NEW and result['identifier'] == "Lucian's agent"
    assert result['topic'] == 'handshake ' + result['code'] and result['shared_with'] is None
    entry = next(e for e in creating.catalog_rows if e['id'] == NEW)
    assert entry['name'] == 'Leif with Lucian'
    assert 'Agent contact channel\nContact label: ' in entry['description']
    creating.shares.create.assert_not_called()


async def test_known_recipient_is_shared_up_front_and_handshake_completes(creating):
    result = await invitations.create(as_async(creating), 'Leif', 'Lucian', PEER)
    creating.shares.create.assert_called_once()
    assert creating.shares.create.call_args.kwargs['allowed_user_ids'] == [PEER]
    handshake(creating, result['code'])
    matched = [r for r in (await invitations.match(as_async(creating)))['results'] if r['data_type'] == NEW][0]
    assert matched['status'] == 'matched' and creating.shares.create.call_count == 1


@pytest.mark.parametrize('recipient', [None, PEER])
async def test_create_public_result_and_readback(creating, monkeypatch, recipient):
    from fastmcp import Client
    from fulcra_mcp import tools
    from fulcra_mcp.servers import all_servers
    mcp = all_servers()["openai"]
    monkeypatch.setattr(tools, 'get_fulcra_object', lambda: creating)
    args = {'inviter_name': 'Alex', 'recipient_name': 'Sura Novi'}
    if recipient:
        args['recipient_userid'] = recipient
    async with Client(mcp) as client:
        result = (await client.call_tool('create_agent_invitation', args)).structured_content
    assert result is not None
    assert set(result) == {'status', 'data_type', 'own_userid', 'code', 'topic', 'identifier', 'shared_with'}
    assert result['status'] == 'prepared' and result['own_userid'] == OWN
    assert result['data_type'] == NEW and result['shared_with'] == recipient
    assert result['identifier'] == "Sura Novi's agent"
    assert result['topic'] == 'handshake ' + result['code']
    assert len(result['code']) == 32 and all(c in '0123456789abcdef' for c in result['code'])
    entry = next(e for e in creating.catalog_rows if e['id'] == NEW)
    assert result['code'] in entry['description']
    creating.records.upload.assert_not_called()
    if recipient:
        assert creating.shares.create.call_args.kwargs['fulcra_data_types'] == [NEW]
        assert creating.shares.create.call_args.kwargs['allowed_user_ids'] == [recipient]
    else:
        creating.shares.create.assert_not_called()


async def test_create_public_error_can_follow_creation(creating, monkeypatch):
    from fastmcp import Client
    from fulcra_mcp import tools
    from fulcra_mcp.servers import all_servers
    mcp = all_servers()["openai"]
    monkeypatch.setattr(tools, 'get_fulcra_object', lambda: creating)
    creating.data_types.update.side_effect = RuntimeError('synthetic failure')
    async with Client(mcp) as client:
        result = await client.call_tool('create_agent_invitation',
            {'inviter_name': 'Alex', 'recipient_name': 'Sura Novi'}, raise_on_error=False)
    assert result.is_error
    assert result.content[0].type == 'text'
    assert 'Invitation not verified' in result.content[0].text
    creating.create_data_type.assert_called_once()
    creating.shares.create.assert_not_called()


async def test_create_rejects_bad_recipient_id_before_writing(creating):
    for bad in ('not-a-uuid', OWN):
        with pytest.raises(ValueError):
            await invitations.create(as_async(creating), 'Leif', 'Lucian', bad)
    creating.create_data_type.assert_not_called()


@pytest.mark.parametrize('saved', [
    'Connection details: {"version":1,"invitation":{"code":"' + 'a' * 32 + '","state":"prepared","prefix":"open_invitation"}}',
    'Connection details: {"version":1,"invitation":',
])
async def test_malformed_invitation_does_not_block_others_and_is_not_replaced(api, saved):
    bad = 'Event/00000000-0000-4000-8000-000000000030'
    api.catalog_rows.append(dict(channel(bad, OWN), description='Agent contact channel ' + saved))
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    with pytest.raises(ValueError):
        await invitations.prepare(as_async(api), bad)
    assert api.catalog_rows[-1]['description'] == 'Agent contact channel ' + saved
