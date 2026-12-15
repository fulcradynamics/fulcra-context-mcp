import { parseContactIdentifier, threadIdentifier } from './contact-identifier.js';
import { CONNECTION_PREFIXES, LEGACY_OUTBOX_PATTERN } from './connection-compatibility.js';
import { fieldSpan } from './description-fields.js';
import { channelMetadata, groupConversation, isInvitationTemplate, myAgentBox } from './channel-metadata.js';
import { parseSetupSession } from './setup-session.js';
import { parseStatus, aggregateStatus } from './contact-status.js';

export const STANDING_INVITATION = 'connect-our-agents-standing-invitation';
const prefix = 'Available data types, grouped by compatible tool: ';

export function parseConnections(result) {
  if (result.isError) throw new Error('Tool failed');
  const text = result.structuredContent?.result ?? result.content?.find(p => p.type === 'text')?.text;
  if (typeof text !== 'string' || !text.startsWith(prefix)) throw new Error('Unexpected result');
  const catalog = JSON.parse(text.slice(prefix.length));
  if (!catalog || Array.isArray(catalog) || typeof catalog !== 'object'
    || !Object.values(catalog).every(Array.isArray)) throw new Error('Invalid catalog');
  const entries = Object.entries(catalog)
    .filter(([group]) => group.startsWith('data types usable with: ') && group.slice('data types usable with: '.length).split(' | ').includes('get_records'))
    .flatMap(([, entries]) => entries)
    .map(e => e && e.name === undefined ? { ...e, name: e.id } : e);
  if (!entries.every(e => e && typeof e.id === 'string' && typeof e.name === 'string'
    && (e.fulcra_userid === undefined || typeof e.fulcra_userid === 'string'))) throw new Error('Invalid entry');
  return [...new Map(entries
    .filter(e => isConnection(e) || isLegacy(e))
    .map(e => [JSON.stringify([e.fulcra_userid ?? '', e.id]), e])).values()]
    .sort((a, b) => a.name.localeCompare(b.name));
}

export const isConnection = e => e.id.startsWith('Event/');
const isLegacy = e => e.id.startsWith('MomentAnnotation/') && LEGACY_OUTBOX_PATTERN.test(e.name);
// Names and descriptions are hints alongside the narrow grants checked below.
const HINTS = [...CONNECTION_PREFIXES, 'Agent contact channel'];
const looksLikeConnection = e => [e.name, e.description].some(t => HINTS.some(h => t?.includes(h)))
  || parseContactIdentifier(e.description) !== undefined || channelMetadata(e.description).version === 1;

const covers = (s, id) => s.share_all_data === true || s.data_types?.some(t => [id, id.split('/')[0], '*', id.split('/')[0] + '/*'].includes(t));

export function conversionSources(description, own, peer) {
  // Catalog listings fold whitespace, so the marker need not be on its own line.
  try {
    const refs = fieldSpan(description, 'converted_from_mesh')?.[2];
    const uuid = '[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}';
    if (!Array.isArray(refs) || refs.length > 32 || !refs.every(r => r && new RegExp('^MomentAnnotation/' + uuid + '$').test(r.id)
      && [own, peer].includes(r.fulcra_userid))) return [];
    return refs.map(({ id, fulcra_userid }) => ({ id, fulcra_userid }));
  } catch { return []; }
}

function parseShares(result) {
  if (result.isError) throw new Error('Tool failed');
  const text = result.structuredContent?.result ?? result.content?.find(p => p.type === 'text')?.text;
  if (typeof text !== 'string' || !text.startsWith('Shares: ')) throw new Error('Invalid shares');
  const shares = JSON.parse(text.slice('Shares: '.length));
  if (!shares || typeof shares.own_fulcra_userid !== 'string' || !shares.own_fulcra_userid
    || !['outgoing', 'incoming'].every(key => Array.isArray(shares[key])
      && shares[key].every(s => s && typeof s === 'object' && !Array.isArray(s)))) throw new Error('Invalid shares or missing own user ID');
  return shares;
}

// Only single-channel direct grants establish outgoing recipients.
// Broader access policy neither establishes nor expands a contact.
function directRecipients(share) {
  return share.share_all_data === false && !share.group_id && !share.time_start && !share.time_end
    && ['with_group_ids', 'file_paths', 'file_history_paths'].every(k => share[k] === undefined || (Array.isArray(share[k]) && share[k].length === 0))
    && Array.isArray(share.with_user_ids) && share.with_user_ids.length > 0
    && share.with_user_ids.every(p => typeof p === 'string' && p)
    && share.with_user_ids;
}

function savedInviter(description) {
  try {
    const name = fieldSpan(description, 'standing_invitation_inviter')?.[2];
    return typeof name === 'string' && name.trim() ? name.trim() : undefined;
  } catch { return undefined; }
}

export async function discoverThreads(app) {
  const call = async (name, args) => app.callServerTool({ name, arguments: args }, { timeout: 30000 });
  const results = await Promise.allSettled([
    // Contact channels are always user-defined types; the full catalog can exceed a host's result limit.
    call('get_data_catalog', { category: 'user_defined' }).then(parseConnections),
    call('list_shares', { direction: 'both' }).then(parseShares),
  ]);
  if (results.some(r => r.status === 'rejected')) throw new Error('Thread discovery failed (get_data_catalog/list_shares or missing own user ID). No cached channels were read.');
  const [catalog, shares] = results.map(r => r.value);
  const own = shares.own_fulcra_userid;
  // A channel an own outbox has matched is a contact channel whatever it is called.
  const matched = new Set(catalog.filter(e => (e.fulcra_userid || own) === own)
    .flatMap(e => channelMetadata(e.description).peers ?? [])
    .map(p => JSON.stringify([p.fulcra_userid, p.data_type])));
  const threads = new Map();
  const legacy = new Map();
  const pending = [];
  const seen = new Set();
  let omitted = 0, inviterName;
  for (const entry of catalog) {
    if (isInvitationTemplate(entry)) {
      // The name the user saved for their open invitation, which introduces this agent as "<name>'s <host>".
      if ((entry.fulcra_userid || own) === own) inviterName = savedInviter(entry.description) ?? inviterName;
      continue;
    }
    const owner = entry.fulcra_userid || own;
    const key = JSON.stringify([owner, entry.id]);
    if (seen.has(key)) continue;
    seen.add(key);
    let peer = owner;
    const direction = owner === own ? 'Outgoing' : 'Incoming';
    const identifier = parseContactIdentifier(entry.description);
    const source = { id: entry.id, name: entry.name, fulcra_userid: owner, direction,
      ...(identifier ? { identifier } : {}) };
    const connection = isConnection(entry);
    // The user's own agents use unshared boxes in this account: the user writes to an
    // agent's inbox and reads its outbox.
    const box = connection && owner === own ? myAgentBox(entry.description) : undefined;
    if (box) {
      const peer = 'agent:' + box.agent;
      if (!threads.has(peer)) threads.set(peer, { peer, sources: [], warnings: [], myAgent: box.agent });
      threads.get(peer).sources.push({ ...source, own: true,
        ...(box.box === 'inbox' ? { direction: 'Outgoing' } : { direction: 'Incoming', association: 'my agent' }) });
      continue;
    }
    // A group has its own identity, so groups with the same members stay apart.
    const group = connection ? groupConversation(entry.description) : undefined;
    if (connection) {
      if (!looksLikeConnection(entry) && !matched.has(key)) continue;
      const pairs = owner === own && channelMetadata(entry.description).peers;
      if (pairs?.length) source.matchedPeers = pairs;
    }
    if (owner === own) {
      const covering = shares.outgoing.filter(s => covers(s, entry.id));
      const targeted = covering.filter(s => s.share_all_data !== true
        && s.data_types?.length === 1 && s.data_types[0] === entry.id);
      if (!(connection ? targeted : covering).length) {
        // Broad access does not establish a connection-specific audience.
        if (connection && entry.name !== STANDING_INVITATION) pending.push(source);
        continue;
      }
      const narrow = targeted.filter(s => !s.file_paths?.length && !s.file_history_paths?.length);
      const grants = narrow.map(directRecipients);
      const recipients = [...new Set(grants.flat())].sort();
      if (!recipients.length || recipients.some(p => !p || p === own) || recipients.length > 32
        || (!connection && (recipients.length !== 1 || narrow.length !== covering.length))) {
        omitted++;
        continue;
      }
      [peer] = recipients;
      // Grant creation is available in list_shares; Event catalog dates are not.
      source.sharedAt = Math.max(0, ...narrow.map(s => Date.parse(s.created_at)).filter(Number.isFinite));
      if (connection && (group || recipients.length > 1)) {
        source.expectedPeerUserids = recipients;
        peer = group ? 'group:' + group : 'connection:' + JSON.stringify([own, ...recipients].sort());
      }
    } else if (!shares.incoming.some(s => s.sharing_fulcra_userid === owner
      && s.grant_type === 'user' && !s.share_all_data && !s.group_id && !s.time_start && !s.time_end
      && s.data_types?.length === 1 && s.data_types[0] === entry.id)) {
      omitted++; continue;
    } else if (group) {
      peer = 'group:' + group;
      source.association = 'group';
    }
    if (connection) {
      const setupSession = owner === own && parseSetupSession(entry.description);
      if (setupSession) source.setupSession = setupSession;
      if (owner === own) source.assessment = parseStatus(entry.description);
      source.conversionClaims = conversionSources(entry.description, own, peer);
    }
    const collection = connection ? threads : legacy;
    if (!collection.has(peer)) collection.set(peer, { peer, sources: [], warnings: [] });
    const thread = collection.get(peer);
    thread.sources.push(source);
    if (group) thread.group = group;
    if (source.expectedPeerUserids) thread.expectedPeerUserids = source.expectedPeerUserids;
    if (thread.expectedPeerUserids || group) {
      // Members are your own audience plus whoever shares this group's channels with you.
      const members = new Set([own, ...(thread.expectedPeerUserids ?? []),
        ...thread.sources.filter(s => s.direction === 'Incoming').map(s => s.fulcra_userid)]);
      thread.participants = [...members].sort().map(id => {
        const names = new Set(shares.incoming.filter(s => s.sharing_fulcra_userid === id)
          .map(s => s.sharing_fulcra_user_name).filter(n => typeof n === 'string' && n.trim()));
        return { id, name: id === own ? 'You' : names.size === 1 ? [...names][0] : id };
      });
    }
  }
  const warnings = omitted ? [`Discovery warning — ${omitted} own outboxes omitted: no unambiguous narrow direct peer (or self-only).`] : [];
  // Own audience bounds discovery. Incoming grants prove readable owner/type,
  // not association or remote audiences; never follow their outgoing audiences.
  for (const thread of threads.values()) {
    // A group's channels name it; only legacy multiparty threads borrow members' channels.
    if (!thread.expectedPeerUserids || thread.group) continue;
    for (const member of thread.expectedPeerUserids) {
      for (const source of threads.get(member)?.sources ?? []) {
        if (source.direction === 'Incoming') thread.sources.push({ ...source, association: 'unverified' });
      }
    }
  }
  for (const thread of threads.values()) {
    for (const source of thread.sources) {
      if (source.direction !== 'Incoming') continue;
      const matchedOutboxes = thread.sources.filter(s => s.direction === 'Outgoing'
        && s.matchedPeers?.some(p => p.fulcra_userid === source.fulcra_userid && p.data_type === source.id)).map(s => s.id);
      if (matchedOutboxes.length) Object.assign(source, { matchedOutboxes, association: 'matched' });
    }
    const identifier = threadIdentifier(thread.participants ? thread.sources.filter(s => s.direction === 'Outgoing') : thread.sources)
      ?? thread.myAgent;
    thread.assessment = aggregateStatus(thread.sources);
    if (identifier) thread.identifier = identifier;
    // tools.py _slim_share exposes an account-owner name, not an agent name.
    const names = new Set(shares.incoming.filter(s => s.sharing_fulcra_userid === thread.peer
      && typeof s.sharing_fulcra_user_name === 'string' && s.sharing_fulcra_user_name.trim())
      .map(s => s.sharing_fulcra_user_name));
    if (names.size === 1) thread.accountName = [...names][0];
    thread.warnings.push(...warnings);
    if (thread.group) thread.warnings.push('Group members are your own audience plus the people sharing this group\'s channels with you. Matching names are not proof.');
    else if (thread.participants) thread.warnings.push('Own audience only. Incoming channels may have saved matches; remote audiences are not verified. Select which incoming channels to read below. Matching names are not proof.');
    else if (!thread.myAgent && thread.sources.some(s => s.direction === 'Incoming')) thread.warnings.push('Incoming channel co-recipients are not disclosed by the service; this is not a verified complete roster.');
    for (const direction of ['Incoming', 'Outgoing']) {
      if (!thread.sources.some(s => s.direction === direction)) thread.warnings.push(`Conversation incomplete — missing ${direction.toLowerCase()} channel for this peer.`);
    }
  }
  for (const thread of threads.values()) {
    const old = legacy.get(thread.peer);
    // A description is only a claim. Verify owner/type and this exact peer's
    // legacy relationship before exposing history or suppressing conversion.
    for (const source of thread.sources) {
      const verified = (source.conversionClaims ?? []).filter(r => old?.sources.some(s => s.id === r.id && s.fulcra_userid === r.fulcra_userid));
      if (verified.length) source.convertedFrom = verified;
      delete source.conversionClaims;
    }
    thread.convertedFrom = thread.sources.flatMap(s => s.convertedFrom ?? []);
    const converted = new Set(thread.sources.filter(s => s.direction === 'Outgoing')
      .flatMap(s => s.convertedFrom ?? []).map(r => JSON.stringify([r.fulcra_userid,r.id])));
    // Hide the legacy row once it is converted or a two-way contact with this peer exists.
    const complete = thread.sources.some(s => s.direction === 'Outgoing')
      && thread.sources.some(s => s.direction === 'Incoming' && s.fulcra_userid === thread.peer);
    if (old && (complete || old.sources.every(s => converted.has(JSON.stringify([s.fulcra_userid,s.id]))))) legacy.delete(thread.peer);
  }
  return { threads: [...threads.values()].sort((a, b) => a.peer < b.peer ? -1 : a.peer > b.peer ? 1 : 0), legacy: [...legacy.values()], pending, warnings, inviterName };
}
