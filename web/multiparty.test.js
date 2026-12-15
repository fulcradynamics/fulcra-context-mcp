import test from 'node:test';
import assert from 'node:assert/strict';
import { discoverThreads } from './connections-discovery.js';
import { hostAgent, messageAddressing, viewingAgent } from './addressing.js';
import schema from '../tests/fixtures/connection-schema.json' with { type: 'json' };

const own='00000000-0000-4000-8000-000000000001', peer='00000000-0000-4000-8000-000000000002', other='00000000-0000-4000-8000-000000000003';
const id='Event/00000000-0000-4000-8000-000000000004';
const entry={id,name:'Shared label',description:'connect-agents-with-anyone channel',...schema};
const share={share_all_data:false,datashare_name:'connect-agents-with-anyone: test',file_paths:[],file_history_paths:[],data_types:[id],with_user_ids:[peer]};
function app(outgoing) { return {callServerTool:async ({name})=>({content:[{type:'text',text: name==='get_data_catalog'
  ? 'Available data types, grouped by compatible tool: '+JSON.stringify({'data types usable with: get_records':[entry,{...entry,fulcra_userid:peer}]})
  : 'Shares: '+JSON.stringify({own_fulcra_userid:own,outgoing,incoming:[{grant_type:'user',sharing_fulcra_userid:peer,datashare_name:share.datashare_name,file_paths:[],file_history_paths:[],data_types:[id]}]})}]})}; }
test('exact owned roster is separate from unpaired incoming and changes identity on revocation',async()=>{
 const result=await discoverThreads(app([share,{...share,with_user_ids:[other]}]));
 const multi=result.threads.find(t=>t.participants?.length===3);
 assert.ok(multi);
 assert.deepEqual(multi.participants.map(p=>p.id),[own,peer,other]);
 assert.equal(multi.sources.length,2);
 assert.equal(multi.sources.find(s=>s.direction==='Incoming').association,'unverified');
 assert.ok(multi.sources.every(s=>s.direction==='Outgoing'||s.fulcra_userid===peer));
 assert.match(multi.warnings.join(' '),/cannot verify|not verified/i);
 assert.equal(result.threads.find(t=>t.peer===peer).sources.length,1);
 const revoked=await discoverThreads(app([share]));
 assert.ok(!revoked.threads.some(t=>t.peer===multi.peer));
});
test('single multi-user grant and separate grants have the same own scope',async()=>{
 const one=await discoverThreads(app([{...share,with_user_ids:[peer,other]}]));
 const several=await discoverThreads(app([share,{...share,with_user_ids:[other]}]));
 assert.deepEqual(one.threads,several.threads);
});
test('overlapping outgoing audiences do not merge by transitivity',async()=>{
 const extra='00000000-0000-4000-8000-000000000009';
 const second='Event/00000000-0000-4000-8000-000000000008';
 const base=app([{...share,with_user_ids:[peer,other]},{...share,data_types:[second],with_user_ids:[other,extra]}]);
 const wrapped={callServerTool:async call=>{
  const result=await base.callServerTool(call);
  if(call.name==='get_data_catalog'){
   const prefix='Available data types, grouped by compatible tool: ';
   const catalog=JSON.parse(result.content[0].text.slice(prefix.length));
   catalog['data types usable with: get_records'].push({...entry,id:second});
   result.content[0].text=prefix+JSON.stringify(catalog);
  }
  return result;
 }};
 const {threads}=await discoverThreads(wrapped);
 const multis=threads.filter(t=>t.participants);
 assert.equal(multis.length,2);
 assert.deepEqual(multis.map(t=>t.expectedPeerUserids),[[peer,other],[other,extra]]);
 assert.ok(multis.every(t=>t.sources.filter(s=>s.direction==='Outgoing').length===1));
});
test('agent addressing is exact-case, not human identity or privacy',()=>{
 assert.equal(messageAddressing({},'chatgpt'),'broadcast');
 assert.equal(messageAddressing({recipients:['other','all']},'chatgpt'),'broadcast');
 assert.equal(messageAddressing({recipients:['chatgpt']},'chatgpt'),'addressed');
 assert.equal(messageAddressing({recipients:['ChatGPT']},'chatgpt'),'other');
 assert.equal(messageAddressing({recipients:[own]},'chatgpt'),'other');
 assert.equal(messageAddressing({recipients:['all']},'all'),'broadcast');
 assert.equal(viewingAgent([{direction:'Incoming',record:{sender:'impostor'}}],undefined,'hermes'),'hermes');
 assert.equal(viewingAgent([{direction:'Outgoing',record:{sender:'Exact'}}]),'Exact');
 assert.equal(viewingAgent([{direction:'Outgoing',record:{sender:'A'}},{direction:'Outgoing',record:{sender:'B'}}],undefined,'chatgpt'),'chatgpt');
 assert.equal(hostAgent({getHostVersion:()=>({name:'Hermes'})}),'hermes');
 assert.equal(hostAgent({getHostVersion:()=>({name:'ChatGPT'})}),'chatgpt');
 assert.equal(hostAgent({getHostVersion:()=>undefined}),'agent');
 assert.equal(hostAgent({getHostVersion:()=>({name:'Hermes'})},'Avery'),"Avery's Hermes");
 assert.equal(hostAgent({getHostVersion:()=>({name:'chatgpt'})},'Avery'),"Avery's ChatGPT");
 assert.equal(hostAgent({getHostVersion:()=>undefined},'Avery'),"Avery's agent");
 assert.equal(viewingAgent([],'<untrusted>'),'<untrusted>');
});

const g1='11111111-1111-4111-8111-111111111111', g2='22222222-2222-4222-8222-222222222222';
const groupChannel=(n,group,owner)=>({...entry,id:`Event/00000000-0000-4000-8000-0000000001${n}`,
 description:'Agent contact channel'+(group?`\nGroup conversation: "${group}"`:''),...(owner?{fulcra_userid:owner}:{})});
function groupApp(catalog,outgoing){
 const incoming=catalog.filter(e=>e.fulcra_userid).map(e=>({grant_type:'user',sharing_fulcra_userid:e.fulcra_userid,
  datashare_name:'connect-our-agents: test',file_paths:[],file_history_paths:[],data_types:[e.id]}));
 return {callServerTool:async ({name})=>({content:[{type:'text',text:name==='get_data_catalog'
  ? 'Available data types, grouped by compatible tool: '+JSON.stringify({'data types usable with: get_records':catalog})
  : 'Shares: '+JSON.stringify({own_fulcra_userid:own,outgoing:outgoing.map(([e,people])=>({...share,data_types:[e.id],with_user_ids:people})),incoming})}]})};
}
const sourceIds=thread=>thread.sources.map(s=>s.id).sort();
test('groups with the same members stay separate from each other and from the private contact',async()=>{
 const [mine,trip,dinner]=[groupChannel(10),groupChannel(11,g1),groupChannel(12,g2)];
 const [theirs,theirTrip,theirDinner]=[groupChannel(20,undefined,peer),groupChannel(21,g1,peer),groupChannel(22,g2,peer)];
 const {threads}=await discoverThreads(groupApp([mine,trip,dinner,theirs,theirTrip,theirDinner],
  [[mine,[peer]],[trip,[peer,other]],[dinner,[peer,other]]]));
 assert.deepEqual(threads.map(t=>t.peer),[peer,'group:'+g1,'group:'+g2]);
 const [p,a,b]=threads;
 assert.deepEqual(sourceIds(a),[trip.id,theirTrip.id].sort());
 assert.deepEqual(sourceIds(b),[dinner.id,theirDinner.id].sort());
 assert.deepEqual(sourceIds(p),[mine.id,theirs.id].sort());
 assert.deepEqual(a.participants.map(x=>x.id),[own,peer,other]);
 assert.deepEqual(a.expectedPeerUserids,[peer,other]);
 assert.equal(a.sources.find(s=>s.direction==='Incoming').association,'group');
});
test('inviting someone keeps a group\'s identity, even when two groups end up with the same members',async()=>{
 const [trip,dinner,theirTrip,theirDinner]=[groupChannel(11,g1),groupChannel(12,g2),groupChannel(21,g1,peer),groupChannel(22,g2,peer)];
 const before=await discoverThreads(groupApp([trip,dinner,theirTrip,theirDinner],[[trip,[peer]],[dinner,[peer,other]]]));
 const after=await discoverThreads(groupApp([trip,dinner,theirTrip,theirDinner],[[trip,[peer,other]],[dinner,[peer,other]]]));
 assert.deepEqual(before.threads.map(t=>t.peer),after.threads.map(t=>t.peer));
 assert.deepEqual(after.threads.map(sourceIds),before.threads.map(sourceIds));
 assert.deepEqual(after.threads[0].expectedPeerUserids,[peer,other]);
});
test('a member sharing a group channel joins the roster but not the audience you send to',async()=>{
 const [trip,theirTrip,otherTrip]=[groupChannel(11,g1),groupChannel(21,g1,peer),groupChannel(31,g1,other)];
 const {threads:[group]}=await discoverThreads(groupApp([trip,theirTrip,otherTrip],[[trip,[peer]]]));
 assert.deepEqual(group.participants.map(x=>x.id),[own,peer,other]);
 assert.deepEqual(group.expectedPeerUserids,[peer]);
});
test('a group channel shared with you before you join opens as that group',async()=>{
 const {threads}=await discoverThreads(groupApp([groupChannel(21,g1,peer)],[]));
 assert.deepEqual(threads.map(t=>t.peer),['group:'+g1]);
 assert.deepEqual(threads[0].participants.map(x=>x.id),[own,peer]);
 assert.equal(threads[0].expectedPeerUserids,undefined);
});
