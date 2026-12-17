import { test, expect } from '@playwright/test';
import { open, own } from './harness.js';

test('internal channels get their own section, badged messages and an unshared send as user',async({page})=>{
 const ui=await open(page,900,{listOnly:true,myAgents:true});
 const section=ui.locator('section').filter({has:ui.getByRole('heading',{name:'My Agents',exact:true})});
 const channel=section.locator('.thread-button').filter({has:ui.locator('.thread-name',{hasText:/^All my agents$/})});
 await expect(channel).toHaveCount(1);
 await channel.click();
 await expect(ui.locator('#message-title')).toHaveText('All my agents');
 const message=ui.locator('#messages .message-row').filter({hasText:'Blocked: which staging database should I migrate?'});
 await expect(message.locator('.my-agent-badge')).toBeVisible();
 await expect(ui.getByRole('button',{name:'End contact'})).toBeHidden();
 await ui.locator('#thread-composer textarea:not([readonly])').fill('Use the March snapshot.');
 await ui.getByRole('button',{name:'Send',exact:true}).click();
 await expect.poll(()=>page.evaluate(()=>window.calls.filter(c=>c.name==='send_agent_contact_message'&&c.arguments.kind!=='ack').length)).toBe(1);
 const sent=await page.evaluate(()=>window.calls.find(c=>c.name==='send_agent_contact_message'&&c.arguments.kind!=='ack').arguments);
 expect(sent).toMatchObject({peer_userid:own,outbox:'Event/my-agents',sender:'user',kind:'reply',in_reply_to:'00000000-0000-4000-8000-0000000000a1'});
 expect(sent.expected_peer_userids).toBeUndefined();
});
