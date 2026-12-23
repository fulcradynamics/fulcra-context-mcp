"""Broader grants may overlap, but never establish or enlarge a contact."""
from copy import deepcopy

import pytest
from conftest import as_async

from fulcra_mcp import agent_invitations as invitations, connection
from test_agent_invitations import api, handshake, incoming, OWN, PEER, OTHER, OUT
from test_end_contact import EndAPI, end
from test_connection_send import OUT as SEND_OUT


async def test_broad_grant_needs_narrow_authority_for_every_expected_recipient():
    backend = EndAPI()
    narrow = deepcopy(backend.datashares[0])
    broad = dict(deepcopy(narrow), share_all_data=True)
    backend.datashares = [broad]
    with pytest.raises(ValueError):
        await connection._authorize(as_async(backend), OWN, PEER, SEND_OUT)
    backend.datashares = [narrow, broad]
    narrow['permissions'].append({'allowed_fulcra_userid': OTHER})
    await connection._authorize(as_async(backend), OWN, PEER, SEND_OUT, [PEER, OTHER])
    with pytest.raises(ValueError):
        await connection._authorize(as_async(backend), OWN, PEER, SEND_OUT)
    narrow['permissions'].pop()
    broad['permissions'].append({'allowed_fulcra_userid': OTHER})
    with pytest.raises(ValueError):
        await connection._authorize(as_async(backend), OWN, PEER, SEND_OUT, [PEER, OTHER])


@pytest.mark.parametrize('change', [
    {'permissions': [{'allowed_fulcra_userid': OTHER}]},
    {'permissions': [{'allowed_fulcra_userid': PEER}, {'allowed_fulcra_userid': OTHER}]},
    {'permissions': []}, {'permissions': [{'allowed_fulcra_userid': OWN}]},
    {'group_permissions': [{'allowed_group_id': OTHER}]}, {'group_id': OTHER},
    {'time_start': '2026-01-01T00:00:00Z'}, {'time_end': '2027-01-01T00:00:00Z'},
    {'file_paths': ['/private/']},
    {'fulcra_data_types': [SEND_OUT, 'file:/private/']},
    {'fulcra_data_types': [SEND_OUT, 'filehistory:/private/']},
])
async def test_broad_access_policy_does_not_change_contact_audience(change):
    backend = EndAPI()
    broad = dict(deepcopy(backend.datashares[0]), share_all_data=True, **change)
    backend.datashares.append(broad)
    await connection._authorize(as_async(backend), OWN, PEER, SEND_OUT)
    assert backend.deleted == [] and backend.updates == []


@pytest.mark.parametrize('change', [
    {'share_all_data': True}, {'fulcra_data_types': ['Event']},
    {'fulcra_data_types': ['Event/*']}, {'fulcra_data_types': ['*']},
])
async def test_end_contact_never_deletes_overlapping_broad_share(change):
    backend = EndAPI()
    narrow_id = backend.datashares[0]['id']
    broad = dict(deepcopy(backend.datashares[0]), **change)
    broad['id'] = '00000000-0000-4000-8000-0000000000ff'
    backend.datashares.append(broad)
    result = await end(backend, archive=True)
    assert result['status'] == 'ended' and result['archived']
    assert result['broader_access_remains'] is True
    assert backend.deleted == [narrow_id] and backend.datashares == [broad]


async def test_incoming_share_all_overlap_does_not_prevent_matching(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    api.shares.list_incoming.return_value.append(dict(incoming(), share_all_data=True,
        fulcra_data_types=[], datashare_name='Personal sharing'))
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    assert api.shares.create.call_count == 1
    assert api.shares.create.call_args.kwargs['share_all_data'] is False


async def test_existing_mixed_selector_overlap_matches_without_creating_shares(api):
    code = (await invitations.prepare(as_async(api), OUT))['code']
    handshake(api, code)
    narrow = dict(id=OTHER, share_all_data=False, fulcra_data_types=[OUT],
        datashare_name='connect-our-agents invitation', permissions=[{'allowed_fulcra_userid': PEER}])
    api.shares.list_outgoing.return_value = [narrow, dict(narrow,
        fulcra_data_types=[OUT, 'StepCount'], datashare_name='Personal sharing')]
    assert (await invitations.match(as_async(api)))['results'][0]['status'] == 'matched'
    api.shares.create.assert_not_called()
    api.shares.delete.assert_not_called()


@pytest.mark.parametrize('open_invitation', [False, True])
async def test_prepare_and_match_with_existing_share_all(api, open_invitation):
    from test_open_invitations import clone_api, respond
    clone_api(api)
    api.shares.list_outgoing.return_value = [dict(id=OTHER, share_all_data=True,
        permissions=[{'allowed_fulcra_userid': OTHER}])]
    code = (await invitations.prepare(as_async(api), OUT, open_invitation=open_invitation))['code']
    (respond if open_invitation else handshake)(api, code)
    result = (await invitations.match(as_async(api)))['results'][0]
    assert result['status'] == 'matched'
    assert api.shares.create.call_count == 1
    created = api.shares.create.call_args.kwargs
    assert created['share_all_data'] is False
    assert created['allowed_user_ids'] == [PEER]
    assert created['fulcra_data_types'] == [result['data_type']]
    assert not open_invitation or result['data_type'] != OUT
    api.shares.delete.assert_not_called()


async def test_standing_and_named_invitation_creation_with_share_all(api):
    from test_open_invitations import clone_api
    clone_api(api)
    broad = dict(id=OTHER, share_all_data=True, permissions=[{'allowed_fulcra_userid': OTHER}])
    api.shares.list_outgoing.return_value = [broad]
    standing = await invitations.standing(as_async(api), 'Alex')
    assert standing['status'] == 'prepared' and standing['inviter_name'] == 'Alex'
    api.shares.create.assert_not_called()
    created = await invitations.create(as_async(api), 'Alex', 'Sam', PEER)
    assert created['shared_with'] == PEER
    assert created['data_type'] != standing['data_type']
    assert api.shares.create.call_count == 1
    assert api.shares.create.call_args.kwargs['share_all_data'] is False
    assert broad in api.shares.list_outgoing.return_value
    api.shares.delete.assert_not_called()


async def test_end_contact_must_verify_narrow_removal_despite_broad_access():
    backend = EndAPI()
    backend.datashares.append(dict(id=OTHER, share_all_data=True))
    backend.delete_datashare = lambda share_id: None
    result = await end(backend, archive=True)
    assert not result['ended'] and result['status'] == 'rejected'
    assert backend.updates == []
