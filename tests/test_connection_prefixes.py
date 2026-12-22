"""Renamed protocol discovery preserves existing data and safety checks."""
import json

import pytest
from fastmcp import Client
from fulcra_mcp.servers import all_servers
mcp = all_servers()["fulcra"]
from fulcra_mcp import tools
from test_mentions import backend, entry


@pytest.mark.parametrize('prefix', ['connect-agents-with-anyone', 'connect-our-agents'])
async def test_search_and_catalog_preserve_both_channel_prefixes(fake_fulcra, prefix, app_capabilities):
    backend(fake_fulcra, [entry('a', 'peer')])
    description = f'{prefix} channel\nconverted_from_mesh: []\n[mesh_identifier: "Test"]'
    fake_fulcra.catalog.list.return_value[0]['description'] = description
    fake_fulcra.shares.list_incoming.return_value[0]['datashare_name'] = f'{prefix}: test'
    async with Client(mcp) as client:
        result = await client.call_tool('search_agent_contacts', {'query': 'Test'})
        assert len(result.structured_content['items']) == 2
        opened = await client.call_tool('open_agent_contacts', {'peer_fulcra_userid': 'peer'})
        assert opened.structured_content['peer_fulcra_userid'] == 'peer'
        catalog = json.loads((await tools.get_data_catalog(data_type='Event/a', fulcra_userid='peer'))
                             .removeprefix('Available data types, grouped by compatible tool: '))
        channel = next(e for entries in catalog.values() for e in entries if e['id'] == 'Event/a')
        assert channel['description'].startswith(f'{prefix} channel ')
        assert channel['fields']
        fake_fulcra.shares.list_incoming.return_value = []
        result = await client.call_tool('search_agent_contacts', {'query': 'Test'})
        assert len(result.structured_content['items']) == 1
