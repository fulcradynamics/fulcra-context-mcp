// Optional recorded decisions; live grants and schema still govern access.
import { fieldSpan } from './description-fields.js';
export function channelMetadata(description) {
  try {
    const value = fieldSpan(description, 'agent_connection')?.[2];
    const uuid = '[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}';
    if (value?.version !== 1 || (value.peers !== undefined && (!Array.isArray(value.peers)
      || !value.peers.every(p => new RegExp('^' + uuid + '$').test(p?.fulcra_userid)
        && new RegExp('^Event/' + uuid + '$').test(p?.data_type))))) return {};
    return value;
  } catch { return {}; }
}

// One of the user's own agents' unshared boxes, as { agent, box }.
export function myAgentBox(description) {
  try {
    const value = fieldSpan(description, 'my_agent')?.[2];
    if (!value || typeof value !== 'object' || Object.keys(value).sort().join() !== 'agent,box'
      || !['inbox', 'outbox'].includes(value.box) || typeof value.agent !== 'string'
      || !value.agent.trim() || value.agent.length > 80) return undefined;
    return value;
  } catch { return undefined; }
}

// The group a channel belongs to; private and legacy channels have none.
export function groupConversation(description) {
  try {
    const value = fieldSpan(description, 'group_conversation')?.[2];
    return /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(value) ? value : undefined;
  } catch { return undefined; }
}

export const isInvitationTemplate = entry => entry.name === 'connect-our-agents-standing-invitation'
  || channelMetadata(entry.description).invitation?.prefix === 'open_invitation';
