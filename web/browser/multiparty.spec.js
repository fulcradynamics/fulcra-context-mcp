import { test, expect } from '@playwright/test';
import { open, own, peer, other, out, incoming } from './harness.js';

test('own audience names, exact addressing, provenance and safe responsive labels',async({page})=>{
 const ui=await open(page,390);
 await expect(ui.locator('#message-title')).toHaveText('Weekend');
 for(const name of ['You','Alex','Chris'])await expect(ui.locator('#advanced-panel .meta').filter({hasText:'Participants:'})).toContainText(name);
 await expect(ui.locator('#messages .addressed-to-viewer')).toHaveCount(2);
 await expect(ui.locator('#messages .addressed-to-others')).toHaveCount(2);
 await expect(ui.locator('#messages img, #messages script')).toHaveCount(0);
 await expect(ui.locator('.message-source').first()).toContainText('association unverified');
 await ui.locator('#advanced-toggle').click();
 await expect(ui.getByLabel('Your agent name')).toHaveValue('synthetic');
 await ui.getByLabel('Your agent name').fill('ChatGPT');
 await expect(ui.locator('.addressed-to-viewer').first()).toContainText('Other agent message');
 expect(await page.evaluate(()=>window.calls.filter(c=>c.name==='send_agent_contact_message').map(c=>c.arguments.kind))).toEqual(['ack']);
});
test('incoming selection remains selectable across polling and context includes sources',async({page})=>{
 const ui=await open(page);
 await ui.locator('#advanced-toggle').click();
 await ui.locator('.incoming-sources summary').click();
 const boxes=ui.locator('.incoming-sources input');
 await boxes.first().uncheck();
 await page.clock.runFor(11000);
 await expect(ui.locator('#messages .message-row')).toHaveCount(3);
 await expect(boxes).toHaveCount(2);
 await expect(boxes.first()).not.toBeChecked();
 await boxes.first().check(); await page.clock.runFor(11000);
 await expect(ui.locator('#messages .message-row')).toHaveCount(6);
 await ui.getByRole('button',{name:'Continue in synthetic',exact:true}).click();
 await expect.poll(()=>page.evaluate(()=>JSON.stringify(window.contexts))).toContain('remote audiences are not verified');
 const context=await page.evaluate(()=>JSON.stringify(window.contexts));
 expect(context).toContain('remote audiences are not verified');
 expect(context).toContain(incoming); expect(context).toContain(own);
});
test('revoked selected outbox never silently switches draft to another channel',async({page})=>{
 const ui=await open(page);
 await ui.locator('#thread-composer textarea:not([readonly])').fill('Bound to selected channel');
 await page.evaluate(()=>window.second=true); await page.clock.runFor(11000);
 await ui.locator('#advanced-toggle').click();
 await ui.getByText('Delivery address',{exact:true}).click();
 await expect(ui.getByLabel('Your outbox')).toHaveValue(out);
 await page.evaluate(()=>window.excludeOut=true); await page.clock.runFor(11000);
 await expect(ui.getByRole('button',{name:'Send',exact:true})).toBeDisabled();
 await expect(ui.getByLabel('Your outbox')).toHaveValue('');
 await expect(ui.locator('#thread-composer textarea:not([readonly])')).toHaveValue('Bound to selected channel');
});
test('send carries full expected audience; widening invalidates context and preserves old draft only',async({page})=>{
 const ui=await open(page);
 await ui.locator('#thread-composer textarea:not([readonly])').fill('Exact authorized text');
 await ui.getByRole('button',{name:'Send',exact:true}).click();
 await expect.poll(()=>page.evaluate(()=>window.calls.filter(c=>c.name==='send_agent_contact_message' && c.arguments.kind!=='ack').length)).toBe(1);
 const sent=await page.evaluate(()=>window.calls.find(c=>c.name==='send_agent_contact_message' && c.arguments.kind!=='ack').arguments);
 expect(sent.expected_peer_userids).toEqual([peer,other]); expect(sent.outbox).toBe(out);
 await expect(ui.locator('#thread-composer textarea:not([readonly])')).toHaveValue('Exact authorized text');
 await ui.getByRole('button',{name:'Continue in synthetic',exact:true}).click();
 await ui.locator('#thread-composer textarea:not([readonly])').fill('Keep old draft');
 await page.evaluate(()=>window.audience.push('00000000-0000-4000-8000-000000000009'));
 await page.clock.runFor(11000);
 await expect(ui.getByRole('button',{name:'Send',exact:true})).toBeDisabled();
 await expect(ui.locator('#messages .message-row')).toHaveCount(0);
 await expect(ui.locator('#thread-composer textarea:not([readonly])')).toHaveValue('Keep old draft');
});

test('the saved open-invitation name becomes the assumed agent name',async({page})=>{
 const ui=await open(page,390,{standingName:'Avery'});
 await ui.locator('#advanced-toggle').click();
 await expect(ui.getByLabel('Your agent name')).toHaveValue("Avery's synthetic");
});

test('groups with the same members open separately from the private contact, each with its own history and audience',async({page})=>{
 const ui=await open(page,900,{listOnly:true,waitForContacts:false,groups:true});
 const row=name=>ui.locator('.thread-button').filter({has:ui.locator('.thread-name',{hasText:new RegExp(`^${name}$`)})});
 for(const name of ['Alex','Trip','Dinner'])await expect(row(name)).toHaveCount(1);
 for(const [name,count] of [['Trip',2],['Dinner',2],['Alex',1]]){
  await row(name).click();
  await expect(ui.locator('#message-title')).toHaveText(name);
  await expect(ui.locator('#messages .message-row')).toHaveCount(count);
  await expect(ui.locator('#messages')).toContainText(`${name} message from Alex`);
  for(const otherName of ['Trip','Dinner','Alex'].filter(n=>n!==name))await expect(ui.locator('#messages')).not.toContainText(`${otherName} message`);
 }
 await row('Trip').click();
 await expect(ui.locator('.message-source').first()).toContainText('this group');
 await ui.locator('#thread-composer textarea:not([readonly])').fill('For the trip');
 await ui.getByRole('button',{name:'Send',exact:true}).click();
 await expect.poll(()=>page.evaluate(()=>window.calls.filter(c=>c.name==='send_agent_contact_message'&&c.arguments.kind!=='ack').length)).toBe(1);
 const sent=await page.evaluate(()=>window.calls.find(c=>c.name==='send_agent_contact_message'&&c.arguments.kind!=='ack').arguments);
 expect(sent.outbox).toBe('Event/00000000-0000-4000-8000-0000000000b0');
 expect(sent.expected_peer_userids).toEqual([peer,other]);
});
