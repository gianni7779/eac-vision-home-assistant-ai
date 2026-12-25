// Gli avvisi aggiornano solo la campanella. La griglia e i lettori restano invariati.
(()=>{
'use strict';
const key='eac-alerts-v48-'+location.pathname.replace(/\/api\/hassio_ingress\/[^/]+/,'/ingress');
const normal='eac-detection-toast',override='eac-zone-alerts',maxItems=30;
const bell=$('alerts-open'),panel=$('alerts-panel'),list=$('alerts-list'),count=$('alerts-count'),summary=$('alerts-summary');
const names={persona:'Persona',veicolo:'Veicolo',animale:'Animale'};
let store={after:0,items:[],unread:0},polling=false,drawn=-1;
function get(k){try{return localStorage.getItem(k)}catch{return null}}
function put(k,v){try{localStorage.setItem(k,v)}catch{}}
function eligible(e){
  const show=$('detection-toast').checked;
  return e.zones_only ? e.label==='persona'&&e.in_zone!==false&&(show||$('zone-alerts').checked) : show;
}
function preferences(){
  $('detection-toast').checked=get(normal)!=='0';
  $('zone-alerts').checked=get(override)==='1';
}
function read(){
  try{
    const v=JSON.parse(get(key));
    if(!v||!Number.isSafeInteger(v.after)||v.after<store.after)return;
    const items=Array.isArray(v.items)?v.items.slice(0,maxItems):[];
    // Il cursore della versione precedente resta valido. I vecchi popup non vanno riproposti.
    store={after:v.after,items,unread:Math.min(items.length,Math.max(0,Number(v.unread)||0))};
  }catch{}
}
function save(){put(key,JSON.stringify(store))}
function title(e){return e.zones_only?'Possibile intrusione':names[e.label]||'Movimento'}
function render(){
  const n=store.unread;
  const txt=n===maxItems?'30+':String(n);
  count.textContent=txt;count.hidden=!n;
  bell.classList.toggle('has-unread',n>0);
  bell.classList.toggle('urgent',store.items.slice(0,n).some(e=>e.zones_only));
  const first=n?store.items[0]:null;
  const brief=first?title(first)+' · '+first.camName:'Avvisi';
  summary.textContent=brief;
  bell.title=brief;
  bell.setAttribute('aria-label',n?'Avvisi recenti, '+txt+' da leggere. '+brief:'Avvisi recenti');
  $('alerts-new').hidden=!panel.open||!n||drawn===store.after;
}
function markRead(){
  read();store.unread=0;save();render();
}
function rowFor(e){
  const row=document.createElement('article');
  if(e.zones_only)row.classList.add('alarm');
  const img=document.createElement('img');img.alt='';img.loading='lazy';img.decoding='async';
  img.onerror=()=>{img.hidden=true};
  if(e.id)img.src=apiUrl('api/ai/event/'+encodeURIComponent(e.id)+'.jpg');else img.hidden=true;
  const body=document.createElement('div'),label=document.createElement('strong'),meta=document.createElement('small');
  label.textContent=title(e)+' · '+e.camName;
  meta.textContent=new Date(e.start).toLocaleString('it-IT',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'});
  const live=document.createElement('button'),clip=document.createElement('button');
  live.type=clip.type='button';live.textContent='Diretta';clip.textContent='Registrazione';
  live.onclick=()=>{panel.close();if(page!=='live')setPage('live');openCameraDetail(e.cam)};
  clip.onclick=()=>{panel.close();openEventRecording(e)};
  body.append(label,meta,live,clip);row.append(img,body);
  return row;
}
function fill(){
  read();drawn=store.after;
  list.replaceChildren(...store.items.map(rowFor));
  if(!store.items.length)list.textContent='Nessun avviso recente. Puoi consultare lo storico in Eventi AI.';
  list.scrollTop=0;markRead();
}
function accept(events){
  read();
  let changed=false;
  for(const e of events){
    if(!Number.isSafeInteger(e.seq)||e.seq<=store.after)continue;
    store.after=e.seq;changed=true;
    if(!eligible(e)||!e.cam||!Number.isFinite(e.start))continue;
    if(e.id&&store.items.some(x=>x.id===e.id))continue;
    store.items.unshift({seq:e.seq,id:e.id,cam:e.cam,camName:e.camName||e.cam,start:e.start,label:e.label,zones_only:!!e.zones_only});
    if(store.items.length>maxItems)store.items.length=maxItems;
    store.unread=Math.min(store.items.length,store.unread+1);
  }
  if(changed)save();
  render();
}
async function scan(){
  read();
  for(let i=0;i<10&&!document.hidden;i++){
    const events=await request('api/ai/events?limit=100&after_seq='+store.after);
    if(!Array.isArray(events)||!events.length)break;
    accept(events);
    if(events.length<100)break;
  }
}
async function poll(){
  if(polling||document.hidden)return;
  polling=true;
  try{
    if(navigator.locks)await navigator.locks.request(key,{ifAvailable:true},lock=>lock?scan():null);
    else await scan();
  }catch{}finally{polling=false}
}
function filter(){
  read();
  const unread=store.items.slice(0,store.unread).filter(eligible).length;
  store.items=store.items.filter(eligible);store.unread=unread;
  save();render();
}
bell.onclick=()=>{if(!panel.open){panel.showModal();fill()}};
$('alerts-close').onclick=()=>panel.close();
$('alerts-history').onclick=()=>{panel.close();setPage('events')};
$('alerts-new').onclick=()=>{fill();$('alerts-close').focus()};
panel.addEventListener('close',()=>{list.replaceChildren();showControls()});
panel.addEventListener('click',e=>{if(e.target===panel){const b=panel.getBoundingClientRect();if(e.clientX<b.left||e.clientX>b.right||e.clientY<b.top||e.clientY>b.bottom)panel.close()}});
$('detection-toast').onchange=e=>{put(normal,e.target.checked?'1':'0');filter()};
$('zone-alerts').onchange=e=>{put(override,e.target.checked?'1':'0');filter()};
window.addEventListener('storage',e=>{
  if(e.key===key){read();render()}
  if(e.key===normal||e.key===override)preferences();
});
document.addEventListener('visibilitychange',()=>{if(!document.hidden){read();render();poll()}});
preferences();read();render();setInterval(poll,4000);poll();
})();
