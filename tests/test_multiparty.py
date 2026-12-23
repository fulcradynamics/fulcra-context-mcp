from copy import deepcopy

import pytest
from conftest import serving
from fulcra_mcp import connection
from test_connection_send import api, send, OWN, PEER, OUT, TARGET

OTHER = '00000000-0000-4000-8000-000000000007'


def add_member(api):
    share = deepcopy(api.datashares[0])
    share['id'] = TARGET
    share['permissions'] = [{'allowed_fulcra_userid': OTHER}]
    api.datashares.append(share)


async def test_exact_expected_audience_and_readback(api):
    add_member(api)
    assert (await send(api))['status'] == 'rejected'
    result = await send(api, expected_peer_userids=[PEER, OTHER], recipients=['AgentCase'])
    assert result['status'] == 'posted'
    assert result['record']['recipients'] == ['AgentCase']
    assert len(api.writes) == 1


@pytest.mark.parametrize('audience', [[], [PEER], [PEER, OTHER, OWN], [PEER, PEER], [OTHER]])
async def test_audience_mismatch_never_writes(api, audience):
    add_member(api)
    assert (await send(api, expected_peer_userids=audience))['status'] == 'rejected'
    assert not api.writes


async def test_revocation_before_write_stops_send(api):
    add_member(api)
    def validate(*args):
        api.datashares.pop()
        return []
    api.validate_records = validate
    assert (await send(api, expected_peer_userids=[PEER, OTHER]))['status'] == 'rejected'
    assert not api.writes


@pytest.mark.parametrize('kind', ['reply', 'ack'])
async def test_multiparty_reply_reference_is_preserved(api, kind):
    add_member(api)
    result = await send(api, expected_peer_userids=[PEER, OTHER], kind=kind, in_reply_to=TARGET)
    assert result['status'] == 'posted'
    assert result['record']['in_reply_to'] == TARGET
    assert result['record']['topic'] == 'chat'


async def test_canonical_send_selects_audience_without_proving_target_owner(api, monkeypatch):
    from fulcra_mcp import tools
    monkeypatch.setattr(tools, 'get_async_fulcra_object', serving(lambda: api))
    add_member(api)
    args = dict(connection=OUT, sender='test', body='hello', record_id=TARGET,
                expected_peer_userids=[PEER, OTHER], reply_to=TARGET)
    assert (await tools.send_agent_message(**args))['status'] == 'posted'
    assert (await tools.send_agent_message(**args, target_peer_userid=OTHER))['status'] == 'posted'
    assert (await tools.send_agent_message(**args, target_peer_userid=PEER))['status'] == 'posted'
    assert (await tools.send_agent_message(**args, target_peer_userid=OWN))['status'] == 'rejected'


async def test_duplicate_exact_grants_preserve_audience(api):
    api.datashares.append(deepcopy(api.datashares[0]))
    assert (await send(api))['status'] == 'posted'


async def test_single_multi_user_grant(api):
    api.datashares[0]['permissions'].append({'allowed_fulcra_userid': OTHER})
    assert (await send(api, expected_peer_userids=[PEER, OTHER]))['status'] == 'posted'


@pytest.mark.parametrize('change', [dict(share_all_data=True), dict(group_permissions=[OTHER]),
    dict(file_paths=['/']), dict(fulcra_data_types=['Event/*'])])
async def test_multiparty_unsafe_covering_grant(api, change):
    add_member(api)
    api.datashares[-1].update(change)
    assert (await send(api, expected_peer_userids=[PEER, OTHER]))['status'] == 'rejected'
    assert not api.writes
