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

// The name of an unshared channel for the user and their own agents; `agents` optionally lists members.
export function internalChannel(description) {
  try {
    const value = fieldSpan(description, 'internal_channel')?.[2];
    const agents = value?.agents ?? [];
    if (!value || typeof value !== 'object' || !Object.keys(value).every(k => k === 'name' || k === 'agents')
      || typeof value.name !== 'string' || !value.name.trim() || value.name.length > 80
      || !Array.isArray(agents) || agents.length > 32 || new Set(agents).size !== agents.length
      || !agents.every(a => typeof a === 'string' && a.length > 0 && a.length <= 128)) return undefined;
    return value.name;
  } catch { return undefined; }
}

// The member agents an internal channel lists, if any.
export const internalMembers = description =>
  internalChannel(description) ? fieldSpan(description, 'internal_channel')[2].agents ?? [] : [];

// An internal channel's default name without a contact label; matches internal_label in
// fulcra_mcp/channel_metadata.py.
export const internalLabel = name =>
  name.startsWith('workspace:') ? `Workspace: ${name.slice('workspace:'.length)}` : `My agents: ${name}`;

export const isInvitationTemplate = entry => entry.name === 'connect-our-agents-standing-invitation'
  || channelMetadata(entry.description).invitation?.prefix === 'open_invitation';
