import { expect } from '@playwright/test';
import { readFile } from 'node:fs/promises';
import { BUNDLE_URL } from '../ui-version.js';
import { sourceBundle } from './source-bundle.js';
const bundle = process.env.CONTACTS_SOURCE ? await sourceBundle() : await readFile(BUNDLE_URL, 'utf8');
const schema = JSON.parse(await readFile(new URL('../../tests/fixtures/connection-schema.json', import.meta.url), 'utf8'));
export const own='00000000-0000-4000-8000-000000000001', peer='00000000-0000-4000-8000-000000000002', other='00000000-0000-4000-8000-000000000003';
export const out='Event/00000000-0000-4000-8000-000000000004', incoming='Event/00000000-0000-4000-8000-000000000005';
// Explicit read-only opener for layout tests. `autoSelect: false` keeps an
// untargeted global launch on the instructional view instead of opening the top contact.
export const readOnlyThread = { listOnly: true, presentation: 'thread', launchPeer: 'connection:' + JSON.stringify([own, peer, other].sort()) };
export async function open(page, width=900, { listOnly = false, waitForContacts = true, holdReads = false, acceptAck = false, ownRecords = [], channelRecords = null, failHistory = false, chat = true, contextOnly = false, presentation = 'global', status = null, launchPeer = null, holdLaunch = false, resourceStartup = false, direct = false, checkStatus = null, second = false, debug = null, autoSelect = true, displayMode = 'fullscreen', availableDisplayModes = undefined, theme = undefined, standingName = undefined, myAgents = false, groups = false } = {}) {
 await page.setViewportSize({width,height:process.env.PW_VIDEO ? 700 : 1100});
 await page.clock.install({time:new Date('2026-10-13T12:00:00Z')});
 await page.clock.pauseAt(new Date('2026-10-13T12:00:01Z'));
 await page.setContent('<iframe style="border:0;width:100%;height:1800px" sandbox="allow-scripts"></iframe>');
 await page.evaluate(({bundle,schema,own,peer,other,out,incoming,holdReads,acceptAck,ownRecords,channelRecords,failHistory,chat,contextOnly,presentation,status,launchPeer,holdLaunch,resourceStartup,direct,checkStatus,second,debug,autoSelect,displayMode,availableDisplayModes,theme,standingName,myAgents,groups})=>{
  window.direct = direct; window.myAgents = myAgents; window.groups = groups;
  window.standingName = standingName;
  window.contactStatus = status;
  window.second = second;
  window.holdReads = holdReads; window.checkStatus = checkStatus;
  window.ownRecords = ownRecords;
  window.channelRecords = channelRecords; window.failHistory = failHistory;
  const frame=document.querySelector('iframe');
  window.calls=[]; window.contexts=[]; window.hostMessages=[]; window.sizes=[]; window.displayRequests=[]; window.audience=[peer,other];
  window.heldDiscovery=[]; window.heldReads=[];
  window.heldContexts=[];
  window.releaseContexts=reject=>window.heldContexts.splice(0).forEach(fn=>fn(reject));
  const reply=(id,result)=>frame.contentWindow.postMessage({jsonrpc:'2.0',id,result},'*');
  window.releaseDiscovery=()=>window.heldDiscovery.splice(0).forEach(fn=>fn());
  window.releaseReads=()=>window.heldReads.splice(0).forEach(fn=>fn());
  addEventListener('message',({data:r,source})=>{
   if(source!==frame.contentWindow)return;

   if(r.method==='ui/notifications/size-changed') {
    window.sizes.push(r.params);
    if (window.followSize) frame.style.height = `${r.params.height}px`;
   }
   if(r.method==='ui/request-display-mode'){ window.displayRequests.push(r.params.mode); reply(r.id,{mode:availableDisplayModes?.includes(r.params.mode)?r.params.mode:displayMode}); }
   if(r.method==='ui/initialize')reply(r.id,{protocolVersion:'2026-01-26',hostInfo:{name:'synthetic',version:'1'},hostContext:{displayMode,availableDisplayModes,theme},hostCapabilities:{...(chat?{message:{text:{}}}:{}),...(chat||contextOnly?{updateModelContext:{text:{}}}:{})}});
   if(r.method==='ui/notifications/initialized') {
    window.releaseLaunch = () => frame.contentWindow.postMessage({jsonrpc:'2.0',method:'ui/notifications/tool-result',params:{structuredContent:{presentation,peer_fulcra_userid:launchPeer}}},'*');
    if (!holdLaunch) window.releaseLaunch();
   }
   if(r.method==='ui/update-model-context'){window.contexts.push(r.params);const respond=reject=>reply(r.id,reject?{isError:true}:{});if(window.holdContexts)window.heldContexts.push(respond);else respond();}
   if(r.method==='ui/message'){window.hostMessages.push(r.params); const respond=()=>reply(r.id,window.rejectMessages?{isError:true}:{}); if(window.holdMessages)window.releaseMessage=respond; else respond();}
   if(r.method!=='tools/call')return;
   window.calls.push(r.params); const {name,arguments:a}=r.params;
   if(name==='get_message_check_status'){reply(r.id,window.checkStatus?{structuredContent:window.checkStatus}:{isError:true});return;}
   if(name==='create_agent_invitation'){reply(r.id,window.failInvite?{isError:true,content:[{type:'text',text:'Synthetic denial.'}]}:{structuredContent:{status:'prepared',own_userid:own,code:'0123456789abcdef0123456789abcdef',topic:'handshake 0123456789abcdef0123456789abcdef',data_type:out,identifier:a.recipient_name+"'s agent",shared_with:a.recipient_userid??null}});return;}
   if(name==='prepare_standing_agent_invitation'){if(a.inviter_name!==undefined)window.standingName=a.inviter_name;reply(r.id,window.failStanding?{isError:true,content:[{type:'text',text:'Synthetic denial.'}]}:{structuredContent:{status:'prepared',own_userid:own,code:'f'.repeat(32),topic:'open_invitation '+'f'.repeat(32),data_type:'Event/standing',inviter_name:window.standingName??''}});return;}
   if(name==='end_agent_contact'){window.excludeOut=true;reply(r.id,{structuredContent:{ended:true,archived:a.archive,status:'ended',broader_access_remains:window.remainingBroadAccess??false}});return;}
   if(name==='match_agent_invitations'){
    const respond=()=>reply(r.id,{structuredContent:{results:window.invitationMatches ?? []}});
    if(window.holdMatches)window.releaseMatch=respond;else respond();
    return;
   }
   const discovery=['get_data_catalog','list_shares'].includes(name);
   if(discovery && window.failDiscovery){reply(r.id,{isError:true,content:[{type:'text',text:'Synthetic discovery failure'}]});return;}
   if(name==='send_agent_contact_message'){
    if(window.sendResult) { window.sendResult(r, reply); return; }
    if(acceptAck && a.kind === 'ack') {
     window.ownRecords.push({id:a.mid,kind:a.kind,body:a.body,sender:a.sender,in_reply_to:a.in_reply_to,start_time:'2026-10-13T12:00:00Z'});
     reply(r.id,{structuredContent:{status:'posted',mid:a.mid,outbox:a.outbox}});
    } else reply(r.id,{structuredContent:{status:'rejected',mid:a.mid,outbox:a.outbox,reason:'Synthetic audience rejection'}});
    return;
   }
   let text;
   if(name==='get_data_catalog')text='Available data types, grouped by compatible tool: '+JSON.stringify({'data types usable with: get_records':[
    ...(window.standingName ? [{id:'Event/standing',name:'connect-our-agents-standing-invitation',description:'Agent contact channel\nInvitation sender: '+JSON.stringify(window.standingName)}] : []),
    ...(window.navigationContact ? [
     {id:'Event/navigation-out',name:'Quiet contact',description:'connect-agents-with-anyone channel'},
     {id:'Event/navigation-in',name:'Quiet contact',fulcra_userid:'navigation-peer',description:'connect-agents-with-anyone channel'},
    ] : []),
    ...(window.direct ? [{id:out.slice(0,-1)+'9',name:'Direct',description:'connect-agents-with-anyone channel'}] : []),
    ...(window.myAgents ? ['inbox','outbox'].map(box=>({id:'Event/my-agent-'+box,name:'connect-our-agents: my agent '+box+' Claude',description:'Agent contact channel\nMy agent: '+JSON.stringify({agent:'Claude',box})})) : []),
    ...[...(window.excludeOwn ? [] : [out]),...(window.second ? [out.slice(0,-1)+'8'] : [])].map(id=>({id,name:'Planning',description:'connect-agents-with-anyone channel\n'+(window.contactStatus?'[contact_status: '+JSON.stringify(window.contactStatus)+']\n':'')+'[mesh_identifier: "'+(window.unnamed ? peer : 'Weekend')+'"]'})),
    ...[peer,other].map(fulcra_userid=>({id:incoming,name:'<img src=x onerror=alert(1)>',fulcra_userid,description:'connect-agents-with-anyone channel'}))]});
   if(name==='list_shares')text='Shares: '+JSON.stringify({own_fulcra_userid:own,outgoing:[
    ...(window.extraOutgoing ?? []),
    ...(window.navigationContact ? [{share_all_data:false,file_paths:[],file_history_paths:[],data_types:['Event/navigation-out'],with_user_ids:['navigation-peer'],datashare_name:'connect-agents-with-anyone: synthetic'}] : []),
    ...(window.direct ? [{share_all_data:false,file_paths:[],file_history_paths:[],data_types:[out.slice(0,-1)+'9'],with_user_ids:[peer],datashare_name:'connect-agents-with-anyone: synthetic'}] : []),
    ...[...(!window.excludeOut ? [out] : []),...(window.second ? [out.slice(0,-1)+'8'] : [])].map(id=>({created_at: id === out ? '2026-10-10T12:00:00Z' : '2026-10-12T12:00:00Z',share_all_data:false,file_paths:[],file_history_paths:[],data_types:[id],with_user_ids:window.audience,datashare_name:'connect-agents-with-anyone: synthetic'}))],incoming:[...(window.navigationContact ? [{sharing_fulcra_userid:'navigation-peer',sharing_fulcra_user_name:'Quiet contact',grant_type:'user',file_paths:[],file_history_paths:[],data_types:['Event/navigation-in'],datashare_name:'connect-agents-with-anyone: synthetic'}] : []), ...(window.excludeIncoming ? [] : [peer,other]).map((id,i)=>({sharing_fulcra_userid:id,sharing_fulcra_user_name:i?'Chris':'Alex',grant_type:'user',file_paths:[],file_history_paths:[],data_types:[incoming],datashare_name:'connect-agents-with-anyone: synthetic'}))]});
   if (window.pairedChannels && discovery) {
    const secondOut = out.slice(0,-1)+'8', secondIn = incoming.slice(0,-1)+'9';
    if (name === 'get_data_catalog') text = 'Available data types, grouped by compatible tool: ' + JSON.stringify({'data types usable with: get_records':
     [[out, own, incoming], [secondOut, own, secondIn], [incoming, peer], [secondIn, peer]].map(([id, owner, match]) => ({id, name: id, fulcra_userid: owner,
      description: match ? (window.namedFields ? 'Connection details: ' : '[agent_connection: ')+JSON.stringify({version:1,peers:[{fulcra_userid:peer,data_type:match}]})+(window.namedFields ? '' : ']') : ''}))});
    else text = 'Shares: ' + JSON.stringify({own_fulcra_userid:own,
     outgoing:[out,secondOut].map(id=>({share_all_data:false,data_types:[id],with_user_ids:[peer]})),
     incoming:[incoming,secondIn].map(id=>({sharing_fulcra_userid:peer,grant_type:'user',data_types:[id]}))});
   }
   if (window.groups && discovery) {
    // A private contact with Alex and two groups with the same members (Alex and Chris).
    const channels = groupChannels(own, peer, other);
    if (name === 'get_data_catalog') text = 'Available data types, grouped by compatible tool: ' + JSON.stringify({'data types usable with: get_records':
     channels.map(c => ({id: c.id, name: c.label, ...(c.owner === own ? {} : {fulcra_userid: c.owner}),
      description: 'Agent contact channel\nContact label: ' + JSON.stringify(c.label) + (c.group ? '\nGroup conversation: ' + JSON.stringify(c.group) : '')}))});
    else text = 'Shares: ' + JSON.stringify({own_fulcra_userid: own,
     outgoing: channels.filter(c => c.owner === own).map(c => ({share_all_data: false, file_paths: [], file_history_paths: [], data_types: [c.id], with_user_ids: c.group ? [peer, other] : [peer]})),
     incoming: channels.filter(c => c.owner !== own).map(c => ({sharing_fulcra_userid: c.owner, sharing_fulcra_user_name: c.owner === peer ? 'Alex' : 'Chris', grant_type: 'user', file_paths: [], file_history_paths: [], data_types: [c.id]}))});
   }
   if(name==='get_records' && a.data_type.startsWith('Event/my-agent-')) {
    const records = a.data_type.endsWith('outbox') ? [{id:'00000000-0000-4000-8000-0000000000a1',start_time:'2026-10-13T11:30:00Z',sender:'Claude',kind:'message',body:'Blocked: which staging database should I migrate?'}] : [];
    text = `Records for ${a.data_type} from start to end: ` + JSON.stringify(a.latest ? records.slice(-1) : records);
   } else if(name==='get_records' && window.groups) {
    const channel = groupChannels(own, peer, other).find(c => c.id === a.data_type && c.owner === (a.fulcra_userid ?? own));
    const records = channel.owner === own ? [] : [{id: a.data_type + '-1', start_time: '2026-10-13T11:00:00Z', sender: channel.owner === peer ? 'Alex' : 'Chris', kind: 'message', body: `${channel.label} message from ${channel.owner === peer ? 'Alex' : 'Chris'}`}];
    text = `Records for ${a.data_type} from start to end: ` + JSON.stringify(a.latest ? records.slice(-1) : records);
   } else if(name==='get_records') {
    if(window.failReads || (window.failHistory && !a.latest)) { reply(r.id,{isError:true,content:[{type:'text',text:'Synthetic read failure'}]}); return; }
    const records = window.emptyRecords || a.data_type.startsWith('Event/navigation-') ? [] : a.fulcra_userid?[
    {id:a.fulcra_userid+'-1',start_time:'2026-10-13T11:00:00Z',sender:'SharedName',kind:'message',body:'Addressed message',recipients:['synthetic']},
    {id:a.fulcra_userid+'-2',start_time:'2026-10-13T11:01:00Z',sender:'SharedName',kind:'message',body:'Other agent message',recipients:['ChatGPT','<script>bad</script>']},
    {id:a.fulcra_userid+'-3',start_time:'2026-10-13T11:02:00Z',sender:'SharedName',kind:'message',body:'Broadcast message',recipients:['all']}
    ]:window.ownRecords;
    const selectedRecords = window.pairedChannels ? (a.fulcra_userid ? [{id:a.data_type+'-message', start_time:a.data_type === incoming ? '2026-10-13T11:00:00Z' : '2026-10-13T11:59:00Z', sender:'Peer',kind:'message',body:a.data_type === incoming ? 'First paired message' : 'Second paired message'}] : []) : records;
    const channelRecords = window.channelRecords?.[JSON.stringify([a.fulcra_userid ?? own, a.data_type])] ?? selectedRecords;
    text=`Records for ${a.data_type} from start to end: `+JSON.stringify(a.latest ? channelRecords.slice(-1) : channelRecords);
   }
   if (discovery && window.unmarkedChannels) text = text.replaceAll('connect-agents-with-anyone', 'Project');
   const respond=()=>reply(r.id,{content:[{type:'text',text}]});
   if(discovery && window.holdDiscovery)window.heldDiscovery.push(respond);
   else if(name==='get_records' && (window.holdReads === true
     || window.holdReads === a.fulcra_userid
     || window.holdReads === (a.fulcra_userid ? 'incoming' : 'outgoing')
     || (window.holdReads === 'history' && !a.latest))) window.heldReads.push(respond);
   else respond();
  });
  function groupChannels(own, peer, other) {
   const trip = '11111111-1111-4111-8111-111111111111', dinner = '22222222-2222-4222-8222-222222222222';
   return [['Alex', undefined, 'a'], ['Trip', trip, 'b'], ['Dinner', dinner, 'c']].flatMap(([label, group, n]) =>
    [own, peer, ...(group ? [other] : [])].map((owner, i) => ({label, group, owner, id: `Event/00000000-0000-4000-8000-0000000000${n}${i}`})));
  }
  frame.srcdoc=bundle.replace('name="connection-presentation" content="global"', `name="connection-presentation" content="${presentation}"`)
    .replace('</head>', resourceStartup ? '<meta name="connection-startup" content="resource"></head>' : '</head>')
    .replace('</head>', autoSelect ? '</head>' : '<script>window.__fulcraDevNoAutoSelect=true;</script></head>')
    .replace(/<meta name="connection-debug"[^>]*>/, debug === null ? '$&' : '')
    .replace('</head>', debug === null || debug === 'missing' ? '</head>' : `<meta name="connection-debug" content="${debug}"></head>`);
 },{bundle,schema,own,peer,other,out,incoming,holdReads,acceptAck,ownRecords,channelRecords,failHistory,chat,contextOnly,presentation,status,launchPeer,holdLaunch,resourceStartup,direct,checkStatus,second,debug,autoSelect,displayMode,availableDisplayModes,theme,standingName,myAgents,groups});
 const ui=page.frameLocator('iframe');
 if (listOnly) { if (waitForContacts) await expect(ui.locator('.thread-button').filter({hasText:'Weekend'})).toBeVisible(); return ui; }
 await ui.locator('.thread-button').filter({hasText:'Weekend'}).click();
 await expect(ui.locator('#messages .message-row')).toHaveCount(6);
 return ui;
}
