"""Open invitations isolate each authenticated responder from the template."""
import json
import pytest
from conftest import as_async
from test_agent_invitations import api, channel, incoming, handshake, OWN, PEER, OTHER, OUT, IN
from fulcra_mcp import agent_invitations as invitations


async def test_open_preparation_is_distinct_and_cannot_switch_modes(api):
    prepared = await invitations.prepare(as_async(api), OUT, open_invitation=True)
    assert prepared['topic'] == 'open_invitation ' + prepared['code']
    assert await invitations.prepare(as_async(api), OUT, open_invitation=True) == prepared
    with pytest.raises(ValueError):
        await invitations.prepare(as_async(api), OUT)
    handshake(api, prepared['code'])
    assert not any(r['status'] == 'matched' for r in (await invitations.match(as_async(api)))['results'])
    api.shares.create.assert_not_called()


def respond(api, code, peer=PEER):
    handshake(api, code, owner=peer)
    api.rows[(peer, IN)][0].update(topic='open_invitation ' + code, sender='Alex')


def clone_api(api):
    def create(base, body):
        id = 'Event/00000000-0000-4000-8000-' + str(100 + len(api.catalog_rows)).zfill(12)
        api.catalog_rows.append(dict(channel(id, OWN), **body))
        api.catalog_rows[-1]['record_spec']['type'] = 'event'  # Inherited from Event by the backend.
        return {'id': id}
    api.create_data_type.side_effect = create


async def test_multiple_responders_get_distinct_outboxes_and_rechecks_do_not_write(api):
    clone_api(api)
    prepared = await invitations.prepare(as_async(api), OUT, open_invitation=True)
    api.catalog_rows.append(channel(IN, OTHER))
    api.shares.list_incoming.return_value.append(incoming(OTHER))
    respond(api, prepared['code'])
    respond(api, prepared['code'], OTHER)
    results = (await invitations.match(as_async(api)))['results']
    assert len(results) == 2
    assert {r['peer_userid'] for r in results} == {PEER, OTHER}
    assert all(r['status'] == 'matched' for r in results)
    assert len({r['data_type'] for r in results}) == 2
    assert OUT not in {r['data_type'] for r in results}
    assert all(r['identifier'] == 'Alex via ' + OUT for r in results)
    created = api.create_data_type.call_count
    assert (await invitations.match(as_async(api)))['results'] == []
    assert api.create_data_type.call_count == created
    assert api.shares.create.call_count == 2
    state = (await invitations._state(as_async(api)))[2]['invitations'][OUT]
    assert state['state'] == 'prepared'
    assert state['prefix'] == 'open_invitation'


@pytest.mark.parametrize('failure', ['create', 'share'])
async def test_uncertain_open_writes_are_not_retried(api, failure):
    clone_api(api)
    code = (await invitations.prepare(as_async(api), OUT, open_invitation=True))['code']
    respond(api, code)
    target = api.create_data_type if failure == 'create' else api.shares.create
    target.side_effect = TimeoutError
    await invitations.match(as_async(api))
    count = target.call_count
    await invitations.match(as_async(api))
    assert target.call_count == count
    api.shares.list_outgoing.return_value = []
    await invitations.match(as_async(api))
    assert target.call_count == count


async def test_template_schema_read_failure_can_recover_before_creation(api, monkeypatch):
    clone_api(api)
    code = (await invitations.prepare(as_async(api), OUT, open_invitation=True))['code']
    respond(api, code)
    original_channel = invitations._channel
    schema = api.catalog.schema.return_value

    async def checked_channel(*args, **kwargs):
        result = await original_channel(*args, **kwargs)
        if args[2] == OUT and kwargs.get('own'):
            api.catalog.schema.side_effect = TimeoutError
        return result

    monkeypatch.setattr(invitations, '_channel', checked_channel)
    created = api.create_data_type.call_count
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    assert api.create_data_type.call_count == created
    monkeypatch.setattr(invitations, '_channel', original_channel)
    api.catalog.schema.side_effect = None
    api.catalog.schema.return_value = schema
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    assert api.create_data_type.call_count == created + 1


async def test_open_prefix_cannot_redeem_individual_code(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    respond(api, code)
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'pending'
    api.shares.create.assert_not_called()


async def test_open_mode_is_available_over_mcp(api, monkeypatch):
    from fastmcp import Client
    from fulcra_mcp import tools
    from fulcra_mcp.servers import all_servers
    mcp = all_servers()["fulcra"]
    monkeypatch.setattr(tools, 'get_fulcra_object', lambda: api)
    async with Client(mcp) as client:
        result = (await client.call_tool('prepare_agent_invitation',
            {'data_type': OUT, 'open_invitation': True})).structured_content
        assert result['topic'] == 'open_invitation ' + result['code']


async def test_bound_outbox_cannot_be_reprepared_after_revocation(api):
    clone_api(api)
    code = (await invitations.prepare(as_async(api), OUT, open_invitation=True))['code']
    respond(api, code)
    result = (await invitations.match(as_async(api)))['results'][0]
    api.shares.list_outgoing.return_value = []
    before = (await invitations._state(as_async(api)))[2]
    with pytest.raises(ValueError):
        await invitations.prepare(as_async(api), result['data_type'])
    assert (await invitations._state(as_async(api)))[2] == before
    assert (await invitations.match(as_async(api)))['results'] == []


async def test_duplicate_channels_from_one_owner_are_ambiguous_not_new_connections(api):
    clone_api(api)
    code = (await invitations.prepare(as_async(api), OUT, open_invitation=True))['code']
    respond(api, code)
    second = IN[:-1] + '1'
    api.catalog_rows.append(channel(second, PEER))
    api.shares.list_incoming.return_value.append(incoming(PEER, second))
    api.rows[(PEER, second)] = api.rows[(PEER, IN)]
    count = api.create_data_type.call_count
    assert all(r['status'] == 'pending' for r in (await invitations.match(as_async(api)))['results'])
    assert api.create_data_type.call_count == count
    api.shares.create.assert_not_called()


async def test_open_responder_gets_label_and_standard_channel_schema_without_private_code(api):
    from fulcra_mcp.contact_identifier import write_contact_identifier, parse_contact_identifier
    clone_api(api)
    api.catalog_rows[0]['description'] = write_contact_identifier('connect-our-agents channel', 'Study group')
    code = (await invitations.prepare(as_async(api), OUT, open_invitation=True))['code']
    respond(api, code)
    api.rows[(PEER, IN)][0]['sender'] = OTHER
    result = (await invitations.match(as_async(api)))['results'][0]
    assert result['status'] == 'matched'
    created = next(e for e in api.catalog_rows if e['id'] == result['data_type'])
    assert parse_contact_identifier(created['description']) == OTHER + ' via Study group'
    from fulcra_api.connections import CHANNEL_FIELDS
    assert json.loads(created['record_spec']['schema'])['properties'] == CHANNEL_FIELDS['properties']
    assert code not in json.dumps(created)
    assert api.shares.create.call_args.kwargs['allowed_user_ids'] == [PEER]


async def test_long_valid_sender_is_bounded_not_replaced_by_generic_label(api):
    clone_api(api)
    code = (await invitations.prepare(as_async(api), OUT, open_invitation=True))['code']
    respond(api, code)
    api.rows[(PEER, IN)][0]['sender'] = 'A' * 128
    result = (await invitations.match(as_async(api)))['results'][0]
    assert result['status'] == 'matched'
    assert result['identifier'].startswith('AAAA')
    assert result['identifier'].endswith(' via ' + OUT)
    assert len(result['identifier']) <= 80


STANDING = 'Event/00000000-0000-4000-8000-000000000040'


@pytest.fixture
def standing_api(api):
    def create(base, body):
        id = STANDING if body['name'] == invitations.STANDING_NAME else 'Event/00000000-0000-4000-8000-' + str(100 + len(api.catalog_rows)).zfill(12)
        api.catalog_rows.append(dict(channel(id, OWN), name=body['name'], description=body['description']))
        return {'id': id}
    api.create_data_type.side_effect = create
    return api


async def test_standing_invitation_is_created_once_and_remembers_the_name(standing_api):
    first = await invitations.standing(as_async(standing_api))
    assert first['data_type'] == STANDING and first['inviter_name'] == ''
    assert first['topic'] == 'open_invitation ' + first['code']
    assert await invitations.standing(as_async(standing_api), 'Leif') == dict(first, inviter_name='Leif')
    assert await invitations.standing(as_async(standing_api)) == dict(first, inviter_name='Leif')
    assert await invitations.standing(as_async(standing_api), '') == first
    assert sum(e.get('name') == invitations.STANDING_NAME for e in standing_api.catalog_rows) == 1
    standing_api.shares.create.assert_not_called()


async def test_standing_responders_get_their_own_outbox_without_the_private_name(standing_api):
    code = (await invitations.standing(as_async(standing_api), 'Leif'))['code']
    respond(standing_api, code)
    result = (await invitations.match(as_async(standing_api)))['results'][0]
    assert result['status'] == 'matched' and result['data_type'] != STANDING
    outbox = next(e for e in standing_api.catalog_rows if e['id'] == result['data_type'])
    assert outbox['name'] == 'Alex via Open invitation'
    assert invitations._inviter_marker(outbox['description']) is None


async def test_standing_name_survives_whitespace_folding(standing_api):
    import re
    from fulcra_mcp.contact_identifier import parse_contact_identifier
    await invitations.standing(as_async(standing_api), 'Leif')
    entry = next(e for e in standing_api.catalog_rows if e['id'] == STANDING)
    folded = re.sub(r'\s+', ' ', entry['description'])
    assert invitations._standing_inviter(folded) == 'Leif'
    assert parse_contact_identifier(entry['description']) == 'Open invitation'
    assert invitations._inviter_marker(invitations._without_inviter(folded)) is None
    entry['description'] = folded
    assert (await invitations.standing(as_async(standing_api), 'Sura'))['inviter_name'] == 'Sura'
    assert parse_contact_identifier(entry['description']) == 'Open invitation'
