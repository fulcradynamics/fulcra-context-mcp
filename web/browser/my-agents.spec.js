import { test, expect } from '@playwright/test';
import { open, own } from './harness.js';

test('internal channels get their own section, badged messages and an unshared send as user from this app',async({page})=>{
 const ui=await open(page,900,{listOnly:true,myAgents:true});
 const section=ui.locator('section').filter({has:ui.getByRole('heading',{name:'My Agents',exact:true})});
 const channel=section.locator('.thread-button').filter({has:ui.locator('.thread-name',{hasText:/^My agents: general$/})});
 await expect(channel).toHaveCount(1);
 // Members sit between the name and the latest message.
 await expect(channel.locator('.thread-members')).toHaveText('You, Claude');
 await expect(channel.locator('.thread-preview')).toBeVisible();
 const [members,preview]=await Promise.all(['.thread-members','.thread-preview'].map(s=>channel.locator(s).boundingBox()));
 expect(members.y).toBeLessThan(preview.y);
 await channel.click();
 await expect(ui.locator('#message-title')).toHaveText('My agents: general');
 const message=ui.locator('#messages .message-row').filter({hasText:'Blocked: which staging database should I migrate?'});
 await expect(message.locator('.my-agent-badge')).toBeVisible();
 const mine=ui.locator('#messages .message-row').filter({hasText:'Migrate staging today.'});
 await expect(mine).toHaveClass(/outgoing/);
 await expect(mine.locator('.message-sender')).toHaveText('You via Context Web');
 await expect(ui.getByRole('button',{name:'End contact'})).toBeHidden();
 await ui.locator('#thread-composer textarea:not([readonly])').fill('Use the March snapshot.');
 await ui.getByRole('button',{name:'Send',exact:true}).click();
 await expect.poll(()=>page.evaluate(()=>window.calls.filter(c=>c.name==='send_agent_contact_message'&&c.arguments.kind!=='ack').length)).toBe(1);
 const sent=await page.evaluate(()=>window.calls.find(c=>c.name==='send_agent_contact_message'&&c.arguments.kind!=='ack').arguments);
 expect(sent).toMatchObject({peer_userid:own,outbox:'Event/my-agents',sender:'user',app:'synthetic',kind:'reply',in_reply_to:'00000000-0000-4000-8000-0000000000a1'});
 expect(sent.expected_peer_userids).toBeUndefined();
});
