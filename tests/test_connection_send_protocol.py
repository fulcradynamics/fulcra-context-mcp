"""Exercise the same HTTP/OAuth server as production, with synthetic clients."""
import json
from datetime import datetime, timezone
from unittest.mock import create_autospec

import pytest

from fulcra_api.core import FulcraAPI

from fulcra_mcp import credentials, tools
from fulcra_mcp.settings import settings
from test_stateless import INITIALIZE, mcp_client
from test_direct_connection_send import ARGS, ENV, GRANT, OUTBOX, PEER


@pytest.mark.parametrize('kind', ['message', 'ack'])
async def test_send_http_auth_and_per_user_isolation(tmp_path, monkeypatch, authorize, kind):
    target = dict(id='00000000-0000-4000-8000-000000000020', kind='message',
                  start_time=datetime.now(timezone.utc).isoformat(), topic='chat')
    args, expected = ARGS.copy(), ENV.copy()
    if kind == 'ack':
        args.update(kind=kind, body='ack', in_reply_to=target['id'])
        expected.update(kind=kind, body='ack', in_reply_to=target['id'])
    incoming = 'Event/00000000-0000-4000-8000-000000000021'
    owners = ['00000000-0000-0000-0000-000000000010', '00000000-0000-0000-0000-000000000011']
    clients = {}
    saved = {}
    for owner in owners:
        fake = create_autospec(FulcraAPI, instance=True)
        fake.get_fulcra_userid.return_value = owner
        fake.resolve_data_type.side_effect = lambda channel, fulcra_userid: [dict(
            id=channel, fulcra_userid=PEER if channel == incoming else owners[0],
            description='connect-our-agents channel', recordable=True, api_version='v1')]
        fake.get_shared_datasets.return_value = [dict(grant_type='user', sharing_fulcra_userid=PEER,
            datashare_name='connect-our-agents: test', fulcra_data_types=[incoming])]
        fake.get_datashares.return_value = [dict(id=GRANT, datashare_name='connect-agents-with-anyone: test', share_all_data=False, fulcra_data_types=[OUTBOX], permissions=[dict(allowed_fulcra_userid=PEER)])]
        fake.validate_records.return_value = []
        saved[owner] = []
        def record(target, rows, version, owner=owner, *, delivery=None):
            assert delivery == 'immediate'
            saved[owner].extend(rows)
            return {'upload_id': 'synthetic'}
        fake.record_data_type.side_effect = record
        clients[owner] = fake
    monkeypatch.setattr(tools.records, 'get_records', lambda api, entry, *args:
                        [target] if entry['id'] == incoming else list(saved[api.get_fulcra_userid()]))
    monkeypatch.setattr(settings, 'fulcra_environment', 'test')
    # Each owner's MCP token stands for an Auth0 token of the same name.
    monkeypatch.setattr(credentials, '_hosted_api', lambda access_token, expires_at: clients[access_token])
    for owner in owners:
        authorize(owner, upstream=owner)
    async with mcp_client(tmp_path) as http:
        async def rpc(token):
            response = await http.post('/mcp', headers={'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'send_agent_contact_message', 'arguments': args}})
            if response.status_code != 200: return response.status_code
            text = response.text
            data = json.loads(next(line[6:] for line in text.splitlines() if line.startswith('data: ')) if text.startswith('event:') else text)
            return data['result']
        for token in ['', 'invalid']:
            assert await rpc(token) == 401
        assert all(not fake.mock_calls for fake in clients.values())
        result = await rpc(owners[0])
        assert isinstance(result, dict)
        assert result['structuredContent']['status'] == 'posted'
        assert result['structuredContent']['record'] == expected
        assert json.loads(result['content'][0]['text']) == result['structuredContent']
        assert saved[owners[0]][0] == expected
        result = await rpc(owners[1])
        assert result['structuredContent']['status'] == 'rejected'
        clients[owners[1]].record_data_type.assert_not_called()
        assert len(saved[owners[0]]) == 1 and saved[owners[1]] == []
