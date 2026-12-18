import test from 'node:test';
import assert from 'node:assert/strict';
import { discoverThreads } from './connections-discovery.js';
import { pendingContacts } from './pending-contacts.js';
import { createLatestReader } from './conversation.js';
import { internalChannel } from './channel-metadata.js';
import schema from '../tests/fixtures/connection-schema.json' with { type: 'json' };

const own = '00000000-0000-4000-8000-000000000001';
const channel = (n, name, agents, label) => ({ id: `Event/00000000-0000-4000-8000-00000000000${n}`, name: `channel ${name}`,
  description: `Agent contact channel\n${label ? `Contact label: ${JSON.stringify(label)}\n` : ''}Internal channel: ${JSON.stringify({ name, ...(agents ? { agents } : {}) })}`, ...schema });
function app(catalog, calls = [], records = []) {
  return { callServerTool: async ({ name, arguments: args }) => {
    calls.push({ name, args });
    const text = name === 'get_data_catalog'
      ? 'Available data types, grouped by compatible tool: ' + JSON.stringify({ 'data types usable with: get_records': catalog })
      : name === 'list_shares' ? 'Shares: ' + JSON.stringify({ own_fulcra_userid: own, outgoing: [], incoming: [] })
      : `Records for ${args.data_type} from start to end: ${JSON.stringify(records)}`;
    return { content: [{ type: 'text', text }] };
  } };
}

test('each internal channel is a connected contact, read and written in this account', async () => {
  // A renamed channel shows its contact label; an unlabelled one, the default name for its field.
  const [main, workspace] = [channel(1, 'general', ['Claude', 'alice-hermes'], 'Team room'), channel(2, 'workspace:research')];
  const discovery = pendingContacts(await discoverThreads(app([main, workspace])));
  assert.deepEqual(discovery.pending, []);
  assert.deepEqual(discovery.threads.map(t => [t.peer, t.identifier, t.sources.map(s => s.id)]),
    [['internal:general', 'Team room', [main.id]], ['internal:workspace:research', 'Workspace: research', [workspace.id]]]);
  assert.deepEqual(discovery.threads[0].warnings, []);
  assert.deepEqual(discovery.threads.map(t => t.members), [['Claude', 'alice-hermes'], []]);
});

test('the user\'s posts are outgoing and their agents\' are incoming, read without a peer user ID', async () => {
  const calls = [];
  const records = [{ id: 'a', start_time: '2026-10-13T11:00:00Z', sender: 'Claude', kind: 'message', body: 'Blocked.' },
    { id: 'b', start_time: '2026-10-13T11:30:00Z', sender: 'user', kind: 'reply', body: 'Use March.', in_reply_to: 'a' }];
  const { threads: [thread] } = await discoverThreads(app([channel(1, 'general')], calls));
  const messages = await createLatestReader(app([], calls, records), Date.parse('2026-10-13T12:00:00Z'))(thread.sources);
  assert.deepEqual(messages.map(m => [m.record.id, m.direction]), [['b', 'Outgoing'], ['a', 'Incoming']]);
  assert.ok(calls.filter(c => c.name === 'get_records').every(c => c.args.fulcra_userid === undefined));
});

test('an internal channel may list its member agents', () => {
  const field = value => `Agent contact channel\nInternal channel: ${JSON.stringify(value)}`;
  assert.equal(internalChannel(field({ name: 'general', agents: ['Claude', 'alice-hermes'] })), 'general');
  assert.equal(internalChannel(field({ name: 'general', agents: ['Claude', 'Claude'] })), undefined);
  assert.equal(internalChannel(field({ name: 'general', agents: 'Claude' })), undefined);
  assert.equal(internalChannel(field({ name: 'general', other: 1 })), undefined);
});
