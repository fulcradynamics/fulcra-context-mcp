import { discoverThreads } from './connections-discovery.js';
import { parseRecords } from './records.js';

// On an internal channel, the user's own posts are outgoing and their agents' are incoming.
const recordDirection = (source, record, direction) => source.internal ? (record.sender === 'user' ? 'Outgoing' : 'Incoming') : direction;

const timestamp = record => {
  const raw = record.recorded_at ?? record.start_time;
  const time = typeof raw === 'string' ? Date.parse(raw) : NaN;
  return Number.isFinite(time) ? time : Infinity;
};

// Latest content plus receipt evidence. A latest read returns ONE record, so
// receipt-ended channels need bounded history, not just client-side filtering.
export async function readLatest(app, sources, now = Date.now(), { resolveContent = true } = {}) {
  return createLatestReader(app, now)(sources, { resolveContent });
}

// One reader per discovered roster. Raw anchors and resolved previews share
// latest requests, but a slow ACK fallback never blocks the history anchor.
export function createLatestReader(app, now = Date.now()) {
  const latest = new Map(), history = new Map();
  const start = now - 30 * 86400000;
  async function read(source, range) {
    const args = { data_type: source.id, ...range };
    if (source.direction === 'Incoming' && !source.own) args.fulcra_userid = source.fulcra_userid;
    const { records, truncated } = parseRecords(await app.callServerTool({ name: 'get_records', arguments: args }, { timeout: 30000 }), source.id);
    if (truncated) throw new Error('Preview incomplete.');
    return records;
  }
  // Share in-flight and successful reads; a failed read is retried next time.
  const shared = (map, key, load) => {
    if (!map.has(key)) {
      const promise = load();
      map.set(key, promise);
      promise.catch(() => { if (map.get(key) === promise) map.delete(key); });
    }
    return map.get(key);
  };
  return async (sources, { resolveContent = true } = {}) => {
    const results = await Promise.allSettled(sources.map(async ({ direction, identifier: _identifier, setupSession: _setupSession, ...source }) => {
      const key = JSON.stringify([source.fulcra_userid, source.id]);
      const channel = { ...source, direction };
      let records = await shared(latest, key, () => read(channel, { latest: true }));
      const ackEnded = resolveContent && records.some(record => record.kind === 'ack');
      if (ackEnded) records = [...records, ...await shared(history, key, () => read(channel, {
        start_time: new Date(start).toISOString(), end_time: new Date(now).toISOString(),
      }))];
      return { ackEnded, messages: records.map(record => ({ record, source, direction: recordDirection(source, record, direction) })) };
    }));
    const failed = results.find(r => r.status === 'rejected');
    if (failed) throw failed.reason;
    let messages = results.flatMap(r => r.value.messages);
    // Only the 30-day window is complete once a channel ends in an ACK, so older
    // content elsewhere cannot be presented as the latest message.
    if (results.some(r => r.value.ackEnded)) messages = messages.filter(({ record }) => record.kind === 'ack' || timestamp(record) >= start);
    return messages.sort((a, b) => timestamp(b.record) - timestamp(a.record));
  };
}

export async function readConversation(app, selected, range, isCurrent = () => true, { discovery: supplied, previous, now } = {}) {
  let discovery;
  try {
    discovery = supplied ?? await discoverThreads(app);
  } catch {
    if (!isCurrent()) return;
    throw new Error('Thread discovery failed (get_data_catalog/list_shares or missing own user ID). No cached channels were read.');
  }
  if (!isCurrent()) return;
  const thread = discovery.threads.find(t => t.peer === selected.peer);
  if (!thread) throw new Error('Peer thread no longer available in refreshed discovery. No cached channels were read.');
  // Per-channel display metadata never enters record provenance.
  const results = await Promise.all(thread.sources.map(async ({ direction, identifier: _identifier, setupSession: _setupSession, assessment: _assessment, ...source }) => {
    const label = `${direction} (${source.fulcra_userid} / ${source.id})`;
    try {
      const args = { data_type: source.id, ...range };
      if (direction === 'Incoming' && !source.own) args.fulcra_userid = source.fulcra_userid;
      const result = await app.callServerTool({ name: 'get_records', arguments: args }, { timeout: 30000 });
      const { records, truncated } = parseRecords(result, source.id);
      return { messages: records.map(record => ({ record, source, direction: recordDirection(source, record, direction), ...(now ? { last_success_at: now } : {}) })), warning: truncated
        ? `Partial result — ${label} truncated. Narrow the date range to see the rest.` : undefined };
    } catch {
      const retained = (previous?.messages ?? []).filter(m => m.source.id === source.id && m.source.fulcra_userid === source.fulcra_userid)
        .map(m => ({ ...m, stale: true }));
      return { messages: retained, warning: `Could not load messages — ${label} (get_records failed or returned an invalid result). Conversation incomplete; retrying automatically.`
        + (retained.length ? ' Stale last-good records retained; access and content not verified current.' : '') };
    }
  }));
  if (!isCurrent()) return;
  const warnings = [...thread.warnings, ...results.flatMap(r => r.warning ? [r.warning] : [])];
  const messages = results.flatMap(r => r.messages).sort((a, b) => timestamp(a.record) - timestamp(b.record));
  return { messages, warnings };
}
