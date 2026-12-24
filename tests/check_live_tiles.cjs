// Run with node tests/check_live_tiles.cjs. No cameras, timers or browser required.
const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
const src=fs.readFileSync(__dirname+'/../eac_vision_ai/web/app.js','utf8');
class Element {
  constructor(tag){this.tag=tag;this.children=[];this.dataset={};this.style={cssText:''};this.classList={add(){},remove(){}}}
  append(el){this.children.push(el);el.parent=this}
  replaceChildren(){this.children=[]}
  replaceWith(el){el.parent=this.parent;this.parent.children.splice(this.parent.children.indexOf(this),1,el)}
  querySelectorAll(sel){
    return this.children.flatMap(e=>[
      ...((sel==='video'?e.tag==='video':e.dataset.id)?[e]:[]),
      ...e.querySelectorAll(sel)])
  }
  removeAttribute(){}
  addEventListener(){}
  setAttribute(){}
  pause(){}
  load(){}
  focus(){ctx.document.activeElement=this}
}
const grid=new Element('grid'), counts=new Map();
const cameras=Array.from({length:7},(_,i)=>({id:String(i),name:'Cam '+i,online:true,recording:true,selected:true,has_source:true}));
const ctx={page:'live',detailCamId:null, visibleIds:'',moveSource:null,reorderMode:false,players:[],budget:8,state:{cameras},
  apiUrl:path=>path, clearTimeout, $:id=>id==='camera-grid'?grid:{}, document:{
    createElement:tag=>new Element(tag),querySelectorAll:()=>grid.querySelectorAll('video')},
  MsePlayer:class {
    constructor(el,id){this.id=id}
    start(){counts.set(this.id,(counts.get(this.id)||0)+1)}
    stop(){assert.ok(!this.stopped);this.stopped=true}
  }};
vm.runInNewContext(src.slice(src.indexOf('function stopPlayers()'),src.indexOf('function setReorderMode('))+
  src.slice(src.indexOf('const VIEW_LAYOUTS='),src.indexOf('function detailStatus(')),ctx);
ctx.renderLive();
const tiles=()=>grid.querySelectorAll('.tile[data-id]');
const original=tiles(), healthy=ctx.players.filter(p=>p.tile!==original[3]);
assert.equal(original.length,7);
assert.equal(grid.children[0].children.length,8);
original[3].style.cssText='grid-row:3;grid-column:4';
original[3].focus();
for(let i=0;i<50;i++){
  cameras[3].online=false;ctx.renderLive();ctx.renderLive();
  assert.equal(ctx.players.length,6);
  assert.equal(tiles()[3].dataset.offline,'true');
  cameras[3].online=true;ctx.renderLive();ctx.renderLive();
  assert.equal(ctx.players.length,7);
  assert.equal(tiles()[3].style.cssText,'grid-row:3;grid-column:4');
  assert.equal(ctx.document.activeElement,tiles()[3]);
  for(const p of healthy){assert.ok(ctx.players.includes(p));assert.ok(!p.stopped);assert.equal(counts.get(p.tile.dataset.id),1)}
}
assert.equal(counts.get('3'),51);
for(const c of cameras)c.online=false;
ctx.renderLive();assert.equal(ctx.players.length,0);
for(const c of cameras)c.online=true;
ctx.renderLive();assert.equal(ctx.players.length,7);
ctx.state.selected_order=['6','1','0','3','2','4','5'];
ctx.renderLive();assert.equal(tiles()[0].dataset.id,'6');
ctx.stopPlayers();assert.equal(ctx.players.length,0);
console.log('OK 50 riconnessioni singole, sei lettori invariati, perdita di rete comune, 7+1, riordino e chiusura');

