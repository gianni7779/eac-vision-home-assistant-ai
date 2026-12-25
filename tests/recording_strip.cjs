// Run with node tests/recording_strip.cjs. No files, streams or network from an installation.
'use strict';
const assert=require('node:assert/strict');
const path=require('node:path');
const fs=require('node:fs');
const vm=require('node:vm');
const web=path.resolve(__dirname,'../eac_vision_ai/web');
const code=fs.readFileSync(path.join(web,'app.js'),'utf8');
const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
const css=fs.readFileSync(path.join(web,'dashboard.css'),'utf8');
const player=html.slice(html.indexOf('class="record-player panel"'),html.indexOf('class="timeline-panel panel"'));
assert.ok(player.includes('id="record-events-list"'));
assert.ok(css.includes('flex-flow:row nowrap'));
assert.ok(code.includes("event.target.closest('.timeline-event')"));
const nodes={};
function element(tag){
 return {tag,children:[],value:'',attr:{},scrollLeft:0,clientWidth:320,offsetWidth:136,
   get scrollWidth(){return this.children.length*144},
   append(...list){for(const node of list){if(typeof node==='object')node.offsetLeft=this.children.length*144;this.children.push(node)}},
   replaceChildren(fragment){this.children=fragment?.children||[]},
   setAttribute(key,v){this.attr[key]=v},removeAttribute(key){delete this.attr[key]},
   addEventListener(name,fn){this[name]=fn},focus(){}};
}
function $(id){
 assert.ok(html.includes('id="'+id+'"'),id);
 return nodes[id]??=element('div');
}
const played=[],messages=[];
const ctx={$,document:{createElement:element,createDocumentFragment:()=>element('frag')},
  recordingSegments:[{name:'2026-10-12_00-00-00.mp4',dur:120},{name:'2026-10-12_00-03-00.mp4',dur:120}],
  recordingIndex:-1,eventRetryTimer:0,preferredRecordingSecond:0,
  clearTimeout,toast:s=>messages.push(s),playRecording:(i,t)=>played.push([i,t])};
function part(a,b){const x=code.indexOf(a),y=code.indexOf(b,x);assert.ok(x>=0&&y>x);return code.slice(x,y)}
vm.runInNewContext(part('function clipClock','function stopRecordingPlayback')+
 part('function seekRecording(seconds','function hideRecordingPreview')+
 part('const archiveStrip=','function renderNoiseTimeline')+'this.ribbon=archiveStrip;',ctx);
const base=new Date(2026,9,12).getTime();
const ev=(id,s,label='persona')=>({id,start:base+s*1000,label,score:.97,end:base+s*1000+1200});
const source=[ev('a',1),ev('b',14,'animale'),ev('c',14,'veicolo'),ev('d',140),ev('e',183)];
const bar=ctx.ribbon,list=$('record-events-list'),count=$('record-events-count'),kind=$('record-event-kind');
const press=n=>$('record-event-'+n).onclick();
bar.load(source.slice().reverse());
assert.equal(list.children.length,5);assert.equal(played.length,0);
press('first');assert.deepEqual(played.at(-1),[0,0]);assert.ok($('record-event-prev').disabled);
press('next');assert.deepEqual(played.at(-1),[0,9]);assert.equal(count.textContent,'2 / 5');
press('next');assert.equal(count.textContent,'3 / 5');assert.equal(played.length,3);
press('next');assert.equal(messages.length,1);assert.equal(played.length,3);
press('next');assert.deepEqual(played.at(-1),[1,0]);assert.ok($('record-event-next').disabled);
press('prev');assert.equal(messages.length,2);
kind.value='animale';kind.onchange();assert.equal(list.children.length,1);
bar.mark(source[2]);assert.equal(kind.value,'');assert.equal(count.textContent,'3 / 5');
assert.equal(list.children[2].attr['aria-current'],'true');
list.keydown({target:list.children[2],key:'ArrowLeft',preventDefault(){}});
assert.equal(count.textContent,'2 / 5');
bar.load(Array.from({length:500},(_,i)=>ev('ev'+i,i/10)));
assert.equal(list.children.length,500);
press('last');assert.equal(count.textContent,'500 / 500');
press('first');assert.equal(count.textContent,'1 / 500');
kind.value='veicolo';kind.onchange();assert.equal(count.textContent,'0');assert.ok($('record-event-next').disabled);
bar.load([]);assert.equal(list.children.length,0);assert.equal(kind.value,'');assert.ok($('record-events').hidden);
console.log('OK: 500 events, same time, filters, keyboard, markers, 5 s lead, gaps, boundaries and camera/day reset');
