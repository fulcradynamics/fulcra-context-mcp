import test from 'node:test';
import assert from 'node:assert/strict';
import { appSlug, originLabel } from './host-label.js';

test('a direct post names the app it came from in its sources', () => {
  assert.equal(appSlug({ getHostVersion: () => ({ name: 'Claude Desktop' }) }), 'claude-desktop');
  assert.equal(appSlug({ getHostVersion: () => undefined }), undefined);
  assert.equal(originLabel({ sources: ['com.fulcradynamics.cli', 'com.fulcradynamics.app.chatgpt'] }), 'ChatGPT');
  assert.equal(originLabel({ sources: ['com.fulcradynamics.app.context-web'] }), 'Context Web');
  assert.equal(originLabel({ sources: ['com.fulcradynamics.app.claude-desktop'] }), 'claude-desktop');
  assert.equal(originLabel({ sources: ['com.fulcradynamics.mcp'] }), undefined);
  assert.equal(originLabel({}), undefined);
});
