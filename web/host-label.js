// Friendly display names for known hosts; unknown hosts keep their raw name.
const HOST_LABELS = { chatgpt: 'ChatGPT' };
export const hostLabel = raw => raw ? (HOST_LABELS[raw.toLowerCase()] ?? raw) : raw;
export const hostName = app => hostLabel(app.getHostVersion()?.name) || 'your agent';

// Messages the user posts from an app carry `com.fulcradynamics.app.<app>` in their sources, so any
// app can show where they came from.
const APP_SOURCE = 'com.fulcradynamics.app.';
const APP_LABELS = { chatgpt: 'ChatGPT', 'context-web': 'Context Web' };
export const appSlug = app => app.getHostVersion()?.name?.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || undefined;
export function originLabel(record) {
  const source = (Array.isArray(record.sources) ? record.sources : []).find(s => typeof s === 'string' && s.startsWith(APP_SOURCE));
  const slug = source?.slice(APP_SOURCE.length);
  return slug ? APP_LABELS[slug] ?? slug : undefined;
}
