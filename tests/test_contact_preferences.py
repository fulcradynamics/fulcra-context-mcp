"""Private preference persistence in one owned Event data type description."""
import json

import pytest
from conftest import as_async
from fastmcp import Client
from fulcra_mcp.servers import all_servers
mcp = all_servers()["fulcra"]
from fulcra_mcp import contact_preferences as policy

OWN = '00000000-0000-4000-8000-000000000001'
CONNECTION = 'Event/00000000-0000-4000-8000-0000000000aa'
PEER = '00000000-0000-4000-8000-000000000002'
PREFS = 'Event/00000000-0000-4000-8000-0000000000ff'


@pytest.fixture
def storage(fake_fulcra):
    fake_fulcra.get_fulcra_userid.return_value = OWN
    fake_fulcra.shares.list_outgoing.return_value = []
    catalog = []
    fake_fulcra.catalog.list.side_effect = lambda **kwargs: [dict(e) for e in catalog]
    def create(data_type, name, *, description=None, **options):
        assert data_type == {'id': 'Event', 'api_version': 'v1'} and not any(options.values())
        catalog.append(dict(id=PREFS, fulcra_userid=OWN, api_version='v1', name=name, description=description))
        return catalog[-1]
    def update(base, type_id, body):
        assert list(body) == ['description']
        next(e for e in catalog if e['id'] == base + '/' + type_id).update(body)
    fake_fulcra.data_types.create.side_effect = create
    fake_fulcra.data_types.update.side_effect = update
    return fake_fulcra, catalog


async def test_native_defaults_guidance_and_verified_update(storage):
    api, catalog = storage
    async with Client(mcp) as client:
        initial = (await client.call_tool('get_fulcra_settings', {})).structured_content
        assert initial['values'] == policy.native_values({k: policy.DEFAULTS[k] for k in policy.SCHEMA})
        assert initial['values']['acknowledge_messages'] is True
        assert initial['values']['share_contact_status'] is True
        assert initial['values']['pause_autonomous_replies'] is False
        assert initial['checking_preferences'] == ''
        assert 'checking_preferences' not in initial['schema']['properties']
        assert initial['layout'][-1]['title'] == 'For more specific preferences, chat with your agent.'
        api.data_types.create.assert_not_called()
        saved = (await client.call_tool('update_fulcra_settings', {'set': {
            'checking_preferences': 'Treecle messages about travel are important.',
            'pause_autonomous_replies': True}})).structured_content
        assert saved['verified'] is True
        current = (await client.call_tool('get_fulcra_settings', {})).structured_content
        assert current['values']['pause_autonomous_replies'] is True
        assert current['checking_preferences'] == 'Treecle messages about travel are important.'
    assert len(catalog) == 1 and catalog[0]['name'] == 'Fulcra Contact Preferences'
    await policy.update(as_async(api), {'notifications': 'none'})
    api.data_types.create.assert_called_once()
    assert json.loads(catalog[0]['description'])['global_preferences']['notifications'] == 'none'


@pytest.mark.parametrize('changes', [dict(acknowledge_messages='true'), dict(unanswered_days=True),
    dict(unanswered_days=0), dict(notifications='always'), dict(interval=30), dict(autonomous_replies=True),
    dict(special_instructions='x'), dict(checking_preferences='x' * 2001), {}])
async def test_invalid_updates_do_not_write(storage, changes):
    api, _ = storage
    async with Client(mcp) as client:
        result = await client.call_tool('update_fulcra_settings', {'set': changes}, raise_on_error=False)
        assert result.is_error
    api.data_types.create.assert_not_called()


async def test_contact_overrides_share_the_document(storage):
    api, _ = storage
    key = policy.scope(CONNECTION, PEER)
    await policy.update(as_async(api), {'notifications': 'none'})
    await policy.set_overrides(as_async(api), key, {'unanswered_days': 5, 'checking_preferences': 'Brief replies.'})
    values, overrides = await policy.contact(as_async(api), key)
    assert values['unanswered_days'] == 5 and values['notifications'] == 'none'
    assert values['checking_preferences'] == 'Brief replies.'
    assert overrides == {'unanswered_days': 5, 'checking_preferences': 'Brief replies.'}
    await policy.set_overrides(as_async(api), key, {})
    assert await policy.contact(as_async(api), key) == (await policy.read(as_async(api)), {})
    assert (await policy.read(as_async(api)))['notifications'] == 'none'
    assert api.data_types.update.call_count == 2


def test_global_pause_applies_to_every_contact():
    paused = {**policy.DEFAULTS, 'pause_autonomous_replies': True}
    assert policy.effective(paused, {'pause_autonomous_replies': False})['pause_autonomous_replies'] is True
    assert policy.effective(policy.DEFAULTS, {'pause_autonomous_replies': True})['pause_autonomous_replies'] is True
    assert policy.effective(policy.DEFAULTS, {'share_contact_status': False})['share_contact_status'] is False


async def test_notification_labels_roundtrip_to_canonical_storage(storage):
    api, catalog = storage
    async with Client(mcp) as client:
        for stored, label in policy.NOTIFICATION_LABELS.items():
            saved = (await client.call_tool('update_fulcra_settings', {'set': {
                'notifications': label, 'attention_new_unmatched_contact': False}})).structured_content
            assert saved['values']['notifications'] == label
            assert (await policy.read(as_async(api)))['notifications'] == stored
            assert (await policy.read(as_async(api)))['attention_new_unmatched_contact'] is False
            key = policy.scope(CONNECTION, PEER)
            await policy.set_overrides(as_async(api), key, {'attention_new_matched_contact': False})
            values, _ = await policy.contact(as_async(api), key)
            assert values['notifications'] == stored
            assert values['attention_new_matched_contact'] is False


@pytest.mark.parametrize('share', [dict(share_all_data=False, fulcra_data_types=[PREFS])])
async def test_shared_preferences_fail_closed(storage, share):
    api, _ = storage
    await policy.update(as_async(api), {'notifications': 'none'})
    api.shares.list_outgoing.return_value = [share]
    with pytest.raises(ValueError):
        await policy.read(as_async(api))
    with pytest.raises(ValueError):
        await policy.update(as_async(api), {'notifications': 'all_messages'})


@pytest.mark.parametrize('share', [dict(share_all_data=True),
    dict(fulcra_data_types=['Event/*']), dict(fulcra_data_types=[PREFS, 'StepCount'])])
async def test_broad_shares_allow_preference_creation_and_updates(storage, share):
    api, _ = storage
    api.shares.list_outgoing.return_value = [share]
    await policy.update(as_async(api), {'notifications': 'none'})
    assert (await policy.read(as_async(api)))['notifications'] == 'none'
    await policy.update(as_async(api), {'notifications': 'all_messages'})
    assert (await policy.read(as_async(api)))['notifications'] == 'all_messages'
    api.shares.create.assert_not_called()
    api.shares.delete.assert_not_called()


@pytest.mark.parametrize('description', ['not json', '{"version":2,"global_preferences":{},"overrides":{}}',
    '{"version":1,"global_preferences":{"autonomous_replies":true},"overrides":{}}',
    '{"version":1,"global_preferences":{},"overrides":{"bad":{}}}'])
async def test_malformed_document_fails_closed(storage, description):
    api, catalog = storage
    catalog.append(dict(id=PREFS, fulcra_userid=OWN, api_version='v1', name=policy.NAME, description=description))
    with pytest.raises(ValueError):
        await policy.read(as_async(api))
    with pytest.raises(ValueError):
        await policy.update(as_async(api), {'notifications': 'none'})
    api.data_types.update.assert_not_called()


async def test_ignores_foreign_and_archived_types_and_detects_unverified_save(storage):
    api, catalog = storage
    catalog.append(dict(id='Event/00000000-0000-4000-8000-0000000000ee', fulcra_userid=PEER,
                        api_version='v1', name=policy.NAME, description='{}'))
    catalog.append(dict(id='Event/00000000-0000-4000-8000-0000000000dd', fulcra_userid=OWN, deprecated=True,
                        api_version='v1', name=policy.NAME, description='{}'))
    assert await policy.read(as_async(api)) == policy.DEFAULTS
    api.data_types.create.side_effect = None
    with pytest.raises(ValueError):
        await policy.update(as_async(api), {'notifications': 'none'})


async def test_user_can_share_preferences_and_app_then_refuses_them(storage):
    api, _ = storage
    await policy.update(as_async(api), {'notifications': 'none'})
    api.shares.create.return_value = {'datashare': {'datashare_id': 'd1'}}
    async with Client(mcp) as client:
        result = await client.call_tool('create_share', {
            'name': 'x', 'with_user_ids': [PEER], 'data_types': [PREFS]})
    assert result.content[0].text.startswith('Created share')
    api.shares.list_outgoing.return_value = [{'share_all_data': False, 'fulcra_data_types': [PREFS]}]
    with pytest.raises(ValueError, match='targeted share'):
        await policy.read(as_async(api))


async def test_real_sdk_create_then_update_description(monkeypatch):
    import httpx

    from conftest import real_sdk
    api = real_sdk(lambda req: transport(req))
    monkeypatch.setattr(api, 'get_token_claims', lambda: {'fulcradynamics.com/userid': OWN})
    monkeypatch.setattr(api.shares, 'list_outgoing', lambda: [])
    row = {}
    methods = []
    def transport(req):
        path = req.url.path
        methods.append(req.method)
        if path == '/data/v1/catalog':
            return httpx.Response(200, content=json.dumps([row] if row else []).encode())
        if req.method == 'GET':
            return httpx.Response(200, content=json.dumps(row).encode())
        body = json.loads(req.content)
        if req.method == 'POST':
            assert path == '/input/v1/data_type/Event'
            assert set(body) == {'name', 'description'} and body['name'] == policy.NAME
            row.update(id=PREFS, fulcra_userid=OWN, api_version='v1', **body)
        else:
            assert path == '/input/v1/data_type/' + PREFS and list(body) == ['description']
            row.update(body)
        return httpx.Response(303, headers={'Location': '/input/v1/data_type/' + PREFS})
    assert (await policy.update(as_async(api), {'acknowledge_messages': False}))['acknowledge_messages'] is False
    assert (await policy.update(as_async(api), {'unanswered_days': 4}))['acknowledge_messages'] is False
    assert methods.count('POST') == 1 and methods.count('PUT') == 1
    assert (await policy.read(as_async(api)))['unanswered_days'] == 4
