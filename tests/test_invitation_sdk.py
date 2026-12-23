"""Exercise real SDK serialization and full JSONL parsing with transport mocked."""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import promql_parser
import pytest
from conftest import as_async
from conftest import real_sdk
from fulcra_api import connections
from fulcra_mcp import agent_invitations as invitations

OWN = '00000000-0000-4000-8000-000000000001'
PEER = '00000000-0000-4000-8000-000000000002'
OUT = 'Event/00000000-0000-4000-8000-000000000010'
IN = 'Event/00000000-0000-4000-8000-000000000020'
STATE = 'Event/00000000-0000-4000-8000-000000000099'


@pytest.mark.parametrize('open_invitation', [False, True])
@pytest.mark.parametrize('partial', [False, True])
@pytest.mark.parametrize('earlier', [False, True])
@pytest.mark.parametrize('hour', [0, 12])
async def test_sdk_invitation_transport_owner_scope_and_partial_reads(monkeypatch, partial, earlier, hour, open_invitation):
    query_end = datetime(2026, 10, 16, hour, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return query_end

    monkeypatch.setattr(invitations, 'datetime', Clock)
    api = real_sdk(lambda req: transport(req))
    monkeypatch.setattr(api, 'get_token_claims', lambda: {'fulcradynamics.com/userid': OWN})
    catalog = [dict(id=id, fulcra_userid=owner, api_version='v1', recordable=owner == OWN,
        record_spec={'type': 'event'}, description='connect-our-agents channel') for id, owner in [(OUT, OWN), (IN, PEER)]]
    outgoing, rows, calls = [], [], []
    individual = 'Event/00000000-0000-4000-8000-000000000030'
    def transport(req):
        url = req.url; query = parse_qs(url.query.decode())
        path, method = url.path, req.method
        calls.append((method, path, query))
        value = None
        if path == '/data/v1/catalog':
            value = [e for e in catalog if e['fulcra_userid'] == query['fulcra_userid'][0]
                     and ('data_type' not in query or e['id'] == query['data_type'][0])]
        elif path.endswith('/schema'):
            assert query['fulcra_userid'] == ([PEER] if IN in path else [OWN])
            value = {'type': 'object', **connections.CHANNEL_FIELDS}
        elif path == '/user/v1/dataset':
            value = [dict(grant_type='self', sharing_fulcra_userid=OWN),
                dict(grant_type='user', sharing_fulcra_userid=PEER,
                     datashare_name='connect-our-agents invitation', fulcra_data_types=[IN], share_all_data=False)]
        elif path == '/user/v1/datashare':
            if method == 'POST':
                body = json.loads(req.content)
                assert body == dict(datashare_name='connect-our-agents invitation', fulcra_user_name=OWN,
                    time_start=None, time_end=None, fulcra_data_types=[individual if open_invitation else OUT], share_all_data=False,
                    permissions=[{'allowed_fulcra_userid': PEER}])
                outgoing.append(dict(id=PEER, **body)); value = outgoing[-1]
            else:
                value = outgoing
        elif path == '/data/v1/records':
            assert query['fulcra_userid'] == [PEER]
            assert query['q'][0].startswith('{__name__="' + IN + '"}[')
            # Exercise the data service's real parser, not just URL encoding.
            try:
                parsed = promql_parser.parse(query['q'][0])
            except ValueError:
                return httpx.Response(422)
            end = parsed.vector_selector.at.at
            assert end - parsed.range == query_end - timedelta(days=365, seconds=1)
            assert end == query_end
            payload = '\n'.join(json.dumps(r) for r in rows).encode()
            return httpx.Response(200, content=payload + (b'\n{"id":' if partial else b'\n'))
        elif path.startswith('/input/v1/data_type/Event'):
            if method == 'GET':
                value = next(e for e in catalog if path.endswith(e['id']))
            else:
                body = json.loads(req.content)
                if method == 'POST':
                    id = individual
                    if id == individual:
                        assert open_invitation
                        schema = json.loads(body['record_spec']['schema'])
                        assert schema['properties'] == connections.CHANNEL_FIELDS['properties']
                        assert set(schema['required']) == set(connections.CHANNEL_FIELDS['required'])
                        body['record_spec']['type'] = 'event'
                    catalog.append(dict(id=id, fulcra_userid=OWN, api_version='v1', recordable=True, **body))
                else:
                    assert method == 'PUT'
                    entry = next(e for e in catalog if path.endswith(e['id']))
                    id = entry['id']
                    assert entry['fulcra_userid'] == OWN
                    entry.update(body)
                return httpx.Response(303, headers={'Location': '/input/v1/data_type/' + id})
        else:
            raise AssertionError((method, path, query))
        return httpx.Response(200, content=json.dumps(value).encode())
    prepared = await invitations.prepare(as_async(api), OUT, open_invitation=open_invitation)
    rows.append(dict(id=PEER, kind='message', sender='Agent', body='hello',
                     topic=prepared['topic'], start_time='2026-10-01T02:00:00.123456+02:00',
                     end_time='2026-10-01T02:00:00.123456+02:00'))
    if earlier:
        # Appended out of order, before Unix epoch/pandas' nanosecond range.
        rows.append(dict(rows[0], id=OWN, start_time='0001-01-02T00:00:00Z', topic='hello'))
    result = await invitations.match(as_async(api))
    if partial:
        assert result['status'] == 'unavailable' and outgoing == []
        assert result['diagnostic'] == {'stage': 'handshake_history', 'category': 'validation'}

    else:
        assert result['results'][0]['status'] == 'matched'
        assert (await invitations.match(as_async(api)))['results'] == []
        assert len(outgoing) == 1
        post = next(i for i, c in enumerate(calls) if c[:2] == ('POST', '/user/v1/datashare'))
        assert any(c[:2] == ('GET', '/user/v1/datashare') for c in calls[post + 1:])
