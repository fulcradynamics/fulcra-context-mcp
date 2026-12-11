import test from 'node:test';
import assert from 'node:assert/strict';
import { discoverThreads } from './connections-discovery.js';
import { pendingContacts } from './pending-contacts.js';
import { createLatestReader } from './conversation.js';
import schema from '../tests/fixtures/connection-schema.json' with { type: 'json' };

const own = '00000000-0000-4000-8000-000000000001';
const box = (n, agent, kind) => ({ id: `Event/00000000-0000-4000-8000-00000000000${n}`, name: `connect-our-agents: my agent ${kind} ${agent}`,
  description: `Agent contact channel\nMy agent: ${JSON.stringify({ agent, box: kind })}`, ...schema });
function app(catalog, calls = []) {
  return { callServerTool: async ({ name, arguments: args }) => {
    calls.push({ name, args });
    const text = name === 'get_data_catalog'
      ? 'Available data types, grouped by compatible tool: ' + JSON.stringify({ 'data types usable with: get_records': catalog })
      : name === 'list_shares' ? 'Shares: ' + JSON.stringify({ own_fulcra_userid: own, outgoing: [], incoming: [] })
      : `Records for ${args.data_type} from start to end: []`;
    return { content: [{ type: 'text', text }] };
  } };
}

test('own agents\' unshared boxes are a contact: write to the inbox, read the outbox', async () => {
  const [inbox, outbox] = [box(1, 'Claude', 'inbox'), box(2, 'Claude', 'outbox')];
  const discovery = pendingContacts(await discoverThreads(app([inbox, outbox])));
  assert.deepEqual(discovery.pending, []);
  const [thread] = discovery.threads;
  assert.equal(thread.peer, 'agent:Claude');
  assert.equal(thread.myAgent, 'Claude');
  assert.equal(thread.identifier, 'Claude');
  assert.deepEqual(thread.sources.map(s => [s.id, s.direction, s.fulcra_userid]),
    [[inbox.id, 'Outgoing', own], [outbox.id, 'Incoming', own]]);
});

test('an inbox with no outbox yet is pending', async () => {
  const discovery = pendingContacts(await discoverThreads(app([box(1, 'Claude', 'inbox')])));
  assert.deepEqual(discovery.threads, []);
  assert.equal(discovery.pending[0].state, 'My agent — waiting for its outbox');
});

test('own boxes are read from this account, without a peer user ID', async () => {
  const calls = [];
  const { threads: [thread] } = await discoverThreads(app([box(1, 'Claude', 'inbox'), box(2, 'Claude', 'outbox')], calls));
  await createLatestReader(app([], calls))(thread.sources);
  const reads = calls.filter(c => c.name === 'get_records');
  assert.equal(reads.length, 2);
  assert.ok(reads.every(c => c.args.fulcra_userid === undefined));
});
