"""Owned metadata updates traverse the real SDK's v1 serialization."""
import copy
import json

import pytest
import httpx

from conftest import SYNTHETIC_TOKEN, FAKE_USER_ID, real_sdk, awaiting

TYPE = 'Event/df10403a-2115-4254-9e49-e48ca0af6f5d'
ENTRY = dict(id=TYPE, fulcra_userid=FAKE_USER_ID, api_version='v1',
             name='Private configuration', description='old', recordable=True,
             record_spec={'type': 'event', 'schema': '{}'}, deprecated=False)


async def test_metadata_uses_real_sdk(call, fake_fulcra, monkeypatch):
    requests = []

    def api_server(request):
        requests.append(request)
        return httpx.Response(200, json={})

    sdk = real_sdk(api_server)
    fake_fulcra.data_types.update.side_effect = awaiting(sdk.data_types.update)
    fake_fulcra.catalog.list.side_effect = [[copy.deepcopy(ENTRY)], [{**ENTRY, 'description': 'new'}]]
    result = json.loads(await call('update_data_type', {
        'data_type': TYPE, 'description': 'new', 'expected_description': 'old'}))
    assert result['verified'] is True
    [request] = requests
    assert request.url.path == '/input/v1/data_type/' + TYPE
    assert request.method == 'PUT'
    assert json.loads(request.content) == {'description': 'new'}
    assert request.headers['Content-Type'] == 'application/json'
    assert request.headers['Authorization'] == 'Bearer ' + SYNTHETIC_TOKEN
    assert fake_fulcra.catalog.list.call_count == 2


@pytest.mark.parametrize('change', [
    {'fulcra_userid': '00000000-0000-0000-0000-000000000001'},
    {'api_version': 'v1alpha1'}, {'deprecated': True}, {'recordable': False},
])
async def test_metadata_rejects_ineligible_type(call, fake_fulcra, change):
    fake_fulcra.catalog.list.return_value = [{**ENTRY, **change}]
    result = json.loads(await call('update_data_type', {'data_type': TYPE, 'description': 'new'}))
    assert result['status'] == 'rejected'
    fake_fulcra.data_types.update.assert_not_called()


async def test_metadata_stale_description_does_not_write(call, fake_fulcra):
    fake_fulcra.catalog.list.return_value = [ENTRY]
    result = json.loads(await call('update_data_type', {
        'data_type': TYPE, 'description': 'new', 'expected_description': 'stale'}))
    assert result['status'] == 'rejected'
    fake_fulcra.data_types.update.assert_not_called()


@pytest.mark.parametrize('after', [ENTRY, {**ENTRY, 'description': 'new', 'name': 'changed'}])
async def test_metadata_unverified_readback_is_uncertain(call, fake_fulcra, after):
    fake_fulcra.catalog.list.side_effect = [[ENTRY], [after]]
    result = json.loads(await call('update_data_type', {'data_type': TYPE, 'description': 'new'}))
    assert result['status'] == 'uncertain'
    assert result['verified'] is False
    assert fake_fulcra.data_types.update.call_count == 1


@pytest.mark.parametrize('base', ['Event', 'Metric'])
async def test_metadata_name_only_preserves_description(call, fake_fulcra, base):
    entry = {**ENTRY, 'id': TYPE.replace('Event/', base + '/')}
    fake_fulcra.catalog.list.side_effect = [[entry], [{**entry, 'name': 'Renamed'}]]
    result = json.loads(await call('update_data_type', {'data_type': entry['id'], 'name': 'Renamed'}))
    assert result['verified'] is True
    fake_fulcra.data_types.update.assert_called_once_with(base, TYPE.split('/')[1], {'name': 'Renamed'})


@pytest.mark.parametrize('data_type', ['Event', 'Event/not-a-uuid', TYPE.replace('-', ''), TYPE.replace('Event/', 'MomentAnnotation/')])
async def test_metadata_invalid_or_legacy_id_never_writes(call, fake_fulcra, data_type):
    result = json.loads(await call('update_data_type', {'data_type': data_type, 'name': 'Renamed'}))
    assert result['status'] == 'rejected'
    fake_fulcra.data_types.update.assert_not_called()
    fake_fulcra.fulcra_api.assert_not_called()


async def test_metadata_write_transport_failure_is_uncertain(call, fake_fulcra):
    fake_fulcra.catalog.list.return_value = [ENTRY]
    fake_fulcra.data_types.update.side_effect = OSError('transport failed')
    result = json.loads(await call('update_data_type', {'data_type': TYPE, 'description': 'new'}))
    assert result['status'] == 'uncertain'
    assert result['verified'] is False
    assert fake_fulcra.data_types.update.call_count == 1
