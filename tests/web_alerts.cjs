// Run with node tests/web_alerts.cjs. Synthetic detections only.
'use strict';
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const assert=require('node:assert/strict');
const web=path.resolve(__dirname,'../eac_vision_ai/web');
const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
const source=fs.readFileSync(path.join(web,'alerts.js'),'utf8');
assert.ok(html.indexOf('web/app.js')<html.indexOf('web/alerts.js'));
assert.ok(!fs.readFileSync(path.join(web,'app.js'),'utf8').includes('detection-toast-card'));
let tick,images=0,controls=0,opened=null,clip=null,calls=0;
const elements={},events=[];
function element(tag){
  if(tag==='img')images++;
  return {children:[],classList:{toggle(){},add(){}},setAttribute(){},focus(){},
    append(...nodes){this.children.push(...nodes)},replaceChildren(...nodes){this.children=nodes},
    addEventListener(name,fn){this[name+'Handler']=fn},
    showModal(){this.open=true},close(){this.open=false;this.closeHandler()}};
}
function $(id){
  assert.ok(html.includes('id="'+id+'"'),id);
  return elements[id]??=element('div');
}
const key='eac-alerts-v48-/ingress/';
const data={[key]:JSON.stringify({after:4,pending:[{id:'old'}]})};
const state=()=>JSON.parse(data[key]);
const context={
  $,location:{pathname:'/api/hassio_ingress/demo/'},navigator:{},page:'live',
  document:{...element('document'),createElement:element},window:element('window'),
  localStorage:{getItem:k=>data[k],setItem:(k,v)=>{data[k]=v}},
  setInterval:fn=>{tick=fn},showControls:()=>controls++,openCameraDetail:id=>opened=id,
  apiUrl:s=>s,openEventRecording:e=>clip=e,setPage:s=>context.page=s,
  request:async url=>{
    calls++;
    const seq=Number(url.split('after_seq=')[1]);
    return events.filter(e=>e.seq>seq).slice(0,100);
  }
};
const add=(seq,props={})=>events.push({seq,cam:'c'+seq,camName:'Camera '+seq,
  id:'id'+seq,start:1800000000000,label:'persona',...props});
(async()=>{
  for(let n=5;n<=11;n++)add(n);
  vm.runInNewContext(source,context);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(state().unread,7);
  assert.equal($('alerts-count').textContent,'7');
  assert.equal(images,0);assert.equal(controls,0);assert.ok(!$('alerts-panel').open);
  add(12,{id:'id11'});await tick();
  assert.equal(state().unread,7);assert.equal(state().after,12);
  $('alerts-open').onclick();
  const list=$('alerts-list');
  assert.equal(list.children.length,7);assert.equal(images,7);assert.equal(state().unread,0);
  add(13);await tick();assert.equal(images,7);assert.equal($('alerts-new').hidden,false);
  $('alerts-new').onclick();assert.equal(list.children.length,8);
  list.children[0].children[1].children[2].onclick();assert.equal(opened,'c13');
  assert.equal(list.children.length,0);
  $('alerts-open').onclick();list.children[1].children[1].children[3].onclick();
  assert.equal(clip.id,'id11');assert.equal(clip.start,1800000000000);
  function toggle(id,checked){const target=$(id);target.checked=checked;target.onchange({target})}
  toggle('detection-toast',false);toggle('zone-alerts',true);
  add(14);add(15,{zones_only:true,label:'veicolo'});add(16,{zones_only:true,in_zone:false});
  add(17,{zones_only:true,in_zone:null});await tick();assert.equal(state().unread,1);
  assert.equal(state().items[0].seq,17);assert.equal(data['eac-zone-alerts'],'1');
  toggle('detection-toast',true);
  for(let n=18;n<=122;n++)add(n);
  const before=calls,photos=images;
  context.document.hidden=true;await tick();assert.equal(calls,before);
  context.document.hidden=false;await tick();assert.equal(calls,before+2);
  assert.equal(state().items.length,30);assert.equal(state().after,122);
  assert.equal($('alerts-count').textContent,'30+');assert.equal(images,photos);
  $('alerts-open').onclick();$('alerts-history').onclick();assert.equal(context.page,'events');
  console.log('OK: 7 cameras, no overlay, deduplication, navigation, zones, paging and bounded history');
})().catch(err=>{console.error(err);process.exitCode=1});
