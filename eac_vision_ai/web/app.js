'use strict';

const $ = id => document.getElementById(id);
const base = location.pathname.endsWith('/') ? location.pathname : location.pathname + '/';
const apiUrl = path => base + path;
let state = null, page = 'live', players = [], visibleIds = '', selectedCam = null, toastTimer = 0, hideTimer = 0, storageDirty = false;
let reorderMode = false, moveSource = null, savingOrder = false;
let recordingSegments = [], recordingEvents = [], recordingNoise = [], recordingIndex = -1, pendingSeek = 0, recordingLoad = 0, recordingPreload = null, recordingPreloadIndex = -1;
let previewIndex = -1, previewOffset = 0, previewLast = 0, previewDragging = false, previewSecond = 0, skipTimelineClick = false;
let detailCamId = null, detailPlayer = null, detailCams = [], detailAudioAvailable = false, detailAudioChecked = false, detailAudioOn = false, preferredRecordingCam = null;
let detailRetryTimer = 0, detailZoom = 1, detailPanX = 0, detailPanY = 0;
let detailPointers = new Map(), detailPinchDistance = 0, detailPinchZoom = 1, detailPanStart = null;
let aiState = null, eventCursor = 0, eventRequest = 0, preferredRecordingDay = null, preferredRecordingSecond = null;
let eventRetryTimer = 0, eventRetryDeadline = 0;
let budget = Number(localStorage.getItem('eac-live-budget') || '16');
if (![4, 8, 16].includes(budget)) budget = 16;
$('live-budget').value = String(budget);

function toast(message) {
  const el = $('toast'); el.textContent = message; el.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove('show'), 3500);
}
async function request(path, options = {}) {
  const response = await fetch(apiUrl(path), {cache:'no-store', ...options});
  if (!response.ok) { const body=(await response.text()).trim(); throw new Error(/^\s*</.test(body) ? `HTTP ${response.status}` : (body.slice(0, 250) || `HTTP ${response.status}`)); }
  return response.json();
}
function showControls() {
  document.body.classList.add('controls-visible');
  clearTimeout(hideTimer);
  hideTimer = setTimeout(() => { if (page === 'live' && !reorderMode && !document.body.classList.contains('menu-open')) document.body.classList.remove('controls-visible'); }, 3500);
}
function setPage(next) {
  if (next !== 'live' && reorderMode) setReorderMode(false);
  if (next !== 'live' && detailCamId) closeCameraDetail(false);
  page = next;
  document.body.classList.toggle('live-mode', page === 'live');
  document.body.classList.remove('menu-open');
  document.body.classList.remove('nav-hover');
  $('nav-backdrop').hidden = true;
  document.body.classList.add('controls-visible');
  for (const name of ['live','recordings','events','settings']) $(name+'-page').hidden = name !== page;
  for (const el of document.querySelectorAll('.nav')) el.classList.toggle('active', el.dataset.page === page);
  $('page-title').textContent = ({live:'Telecamere',recordings:'Registrazioni',events:'Eventi AI',settings:'Impostazioni'})[page];
  $('top-subtitle').textContent = page === 'live' ? 'Vista Principale' : 'EAC Vision AI Home Assistant';
  $('live-budget-label').hidden = page !== 'live';
  $('reorder-button').hidden = page !== 'live';
  if (page !== 'live') { stopPlayers(); visibleIds = ''; }
  if (page !== 'recordings') stopRecordingPlayback();
  if (page === 'live') renderLive(true);
  if (page === 'recordings') loadRecordings();
  if (page === 'settings') renderSettings();
  if (page === 'settings') loadAISettings();
  if (page === 'events') loadEvents();
  showControls();
}

function stopPlayers() {
  players.forEach(p => p.stop()); players = [];
  for (const video of document.querySelectorAll('#camera-grid video')) { video.pause(); video.removeAttribute('src'); video.load(); video.style.display='none'; }
}
function cameraRows(n) {
  const w = $('camera-grid').clientWidth || innerWidth, h = $('camera-grid').clientHeight || innerHeight;
  let best = 1, score = Infinity;
  for (let rows=1; rows<=n; rows++) {
    const avg = n/rows, ratio = (w/avg)/(h/rows);
    const cost = Math.abs(Math.log(ratio/(16/9))) + (rows * Math.ceil(avg)-n)*.06;
    if (cost < score) { score=cost; best=rows; }
  }
  const result=[], quotient=Math.floor(n/best), extra=n%best;
  for (let i=0;i<best;i++) result.push(quotient+(i<extra?1:0));
  return result;
}
function orderedLiveCameras() {
  const selected = state.cameras.filter(cam => cam.selected && cam.has_source);
  const order = Array.isArray(state.selected_order) ? state.selected_order : [];
  const byId = new Map(selected.map(cam => [cam.id, cam]));
  return [...order.map(id => byId.get(id)).filter(Boolean), ...selected.filter(cam => !order.includes(cam.id))].slice(0, 16);
}
function setReorderMode(enabled) {
  reorderMode = enabled; moveSource = null;
  document.body.classList.toggle('reorder-mode', enabled);
  $('reorder-button').textContent = enabled ? 'Fine' : 'Sposta';
  $('reorder-button').setAttribute('aria-pressed', String(enabled));
  $('reorder-help').hidden = !enabled;
  for (const tile of document.querySelectorAll('#camera-grid .tile')) {
    tile.draggable = enabled;
    tile.classList.remove('move-source', 'move-target');
    tile.setAttribute('aria-label', (enabled ? 'Sposta ' : 'Apri ') + (state?.cameras.find(cam => cam.id === tile.dataset.id)?.name || 'telecamera'));
  }
  showControls();
}
async function moveSelectedCamera(from, to) {
  if (savingOrder || !state || from === to) return;
  const view = (state.views || [])[0];
  if (view && VIEW_LAYOUTS[view.layout]) {
    const source = view.slots.indexOf(from), target = view.slots.indexOf(to);
    if (source < 0 || target < 0) return;
    const views = state.views.map(item => ({...item, slots:[...item.slots]}));
    [views[0].slots[source], views[0].slots[target]] = [views[0].slots[target], views[0].slots[source]];
    savingOrder = true;
    try {
      const saved = await request('api/views', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({views})});
      state.views = saved.views;
      moveSource = null;
      renderLive(true);
      toast('Posizione salvata su tutti i dispositivi');
    } catch (error) { toast('Posizione non salvata: ' + error.message); }
    finally { savingOrder = false; }
    return;
  }
  const visible = orderedLiveCameras().map(cam => cam.id);
  const source = visible.indexOf(from), target = visible.indexOf(to);
  if (source < 0 || target < 0) return;
  visible.splice(target, 0, visible.splice(source, 1)[0]);
  const visibleSet = new Set(visible), current = state.selected_order;
  let index = 0;
  const order = current.map(id => visibleSet.has(id) ? visible[index++] : id);
  savingOrder = true;
  try {
    const saved = await request('api/view/order', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({order})});
    state.selected_order = saved.selected_order;
    moveSource = null;
    renderLive(true);
    toast('Ordine salvato nella vista Principale');
  } catch (error) { toast('Ordine non salvato: ' + error.message); }
  finally { savingOrder = false; }
}
function chooseLiveTile(id) {
  if (!reorderMode) { openCameraDetail(id); return; }
  if (savingOrder) return;
  if (!moveSource) {
    moveSource = id;
    for (const tile of document.querySelectorAll('#camera-grid .tile')) tile.classList.toggle('move-source', tile.dataset.id === id);
    toast('Ora tocca la posizione in cui vuoi spostare la telecamera');
  } else if (moveSource === id) {
    moveSource = null;
    for (const tile of document.querySelectorAll('#camera-grid .tile')) tile.classList.remove('move-source');
  } else moveSelectedCamera(moveSource, id);
}
// Fire TV remotes provide directional keys, not drag-and-drop. While the
// existing "Sposta" mode is active, each arrow swaps the focused tile.
document.addEventListener('keydown', event => {
  if ($('alerts-panel')?.open) return;
  if (!reorderMode || page !== 'live' || detailCamId) return;
  const delta = ({ArrowLeft:-1, ArrowUp:-1, ArrowRight:1, ArrowDown:1})[event.key];
  if (!delta) return;
  const tiles = [...document.querySelectorAll('#camera-grid .tile[data-id]')];
  const active = event.target.closest?.('#camera-grid .tile[data-id]');
  if (!active) return;
  const from = tiles.indexOf(active), to = from + delta;
  if (to < 0 || to >= tiles.length) return;
  event.preventDefault();
  moveSelectedCamera(active.dataset.id, tiles[to].dataset.id);
});
// Viste condivise con le app (stessi layout di EAC Vision PC/TV): [x, y, larghezza, altezza]
const VIEW_LAYOUTS={
  L6:{cols:3,rows:3,cells:[[0,0,2,2],[2,0,1,1],[2,1,1,1],[0,2,1,1],[1,2,1,1],[2,2,1,1]]},
  L7:{cols:3,rows:4,cells:[[0,0,2,3],[2,0,1,1],[2,1,1,1],[2,2,1,1],[2,3,1,1],[0,3,1,1],[1,3,1,1]]},
  L8:{cols:4,rows:4,cells:[[0,0,3,3],[3,0,1,1],[3,1,1,1],[3,2,1,1],[0,3,1,1],[1,3,1,1],[2,3,1,1],[3,3,1,1]]},
  L13:{cols:4,rows:4,cells:[[1,1,2,2],[0,0,1,1],[1,0,1,1],[2,0,1,1],[3,0,1,1],[0,1,1,1],[3,1,1,1],[0,2,1,1],[3,2,1,1],[0,3,1,1],[1,3,1,1],[2,3,1,1],[3,3,1,1]]}
};
function currentView(){const v=(state&&state.views||[])[0];return v&&VIEW_LAYOUTS[v.layout]?v:null}
function mainLiveView(cams){
  const saved=currentView();
  // 7+1 = sette camere e il riquadro vuoto in basso a destra (L8).
  if(cams.length===7||cams.length===8){
    const slots=cams.map(cam=>cam.id);if(cams.length===7)slots.push(null);
    return saved&&saved.layout==='L8'&&saved.slots?.length===8?saved:{id:'web-l8',name:'Vista 7+1',layout:'L8',slots};
  }
  return saved;
}
function renderViewGrid(grid, view){
  const def=VIEW_LAYOUTS[view.layout],box=document.createElement('div');box.className='view-grid';
  box.style.gridTemplateColumns=`repeat(${def.cols},1fr)`;box.style.gridTemplateRows=`repeat(${def.rows},1fr)`;
  def.cells.forEach((c,i)=>{
    const cam=state.cameras.find(x=>x.id===view.slots[i]);
    const tile=cam?makeTile(cam,true):Object.assign(document.createElement('div'),{className:'tile'});
    tile.style.gridColumn=(c[0]+1)+' / span '+c[2];tile.style.gridRow=(c[1]+1)+' / span '+c[3];box.append(tile);
  });
  grid.append(box);
}
function makeTile(cam, live) {
  const tile = document.createElement('div'); tile.className='tile'; tile.dataset.id=cam.id;
  // Telecamera staccata (il registratore non riceve i suoi fotogrammi): niente istantanee né live da
  // richiedere, solo l'avviso. Le altre continuano senza ricostruzioni continue della griglia.
  const offline=cam.online===false;
  tile.dataset.offline=String(offline);
  tile.dataset.live=String(live);
  if (offline) {
    const note=document.createElement('div'); note.className='tile-offline'; note.textContent='Telecamera offline'; tile.append(note);
  } else {
  const image = document.createElement('img'); image.className='tile-snapshot'; image.alt=''; image.loading='lazy'; image.draggable=false; image.src=apiUrl('api/snapshot/'+encodeURIComponent(cam.id)+'?quick=1&t='+Date.now()); tile.append(image);
  if (live) {
    const video=document.createElement('video'); video.autoplay=true; video.muted=true; video.playsInline=true; video.style.opacity='0';
    video.addEventListener('playing',()=>{video.style.opacity='1'});
    tile.append(video);
    const mjpeg=document.createElement('img'); mjpeg.className='live-fallback'; mjpeg.alt=''; mjpeg.draggable=false; mjpeg.hidden=true; tile.append(mjpeg);
    const error=document.createElement('div'); error.className='tile-error'; error.hidden=true; tile.append(error);
    let fallbackTimer=0, disposed=false;
    const startMjpegFallback=message => {
      // Controlla l'attributo reale: dopo removeAttribute('src'), la proprietà
      // .src può comunque risolvere all'URL della pagina e bloccare il retry.
      if (disposed || mjpeg.getAttribute('src')) return;
      // Durante l'avvio del relay lascia visibile l'ultima snapshot: Echo Show
      // altrimenti mostra un riquadro grigio finché il primo frame MJPEG arriva.
      video.style.display='none'; image.style.display='';
      error.textContent=message+' · live alternativo…'; error.hidden=false;
      mjpeg.src=apiUrl('api/mjpeg?cam='+encodeURIComponent(cam.id)+'&sub=1&h=360&fps=5&t='+Date.now()); mjpeg.hidden=false;
    };
    mjpeg.addEventListener('load',()=>{error.hidden=true;error.textContent='';image.style.display='none';mjpeg.hidden=false});
    mjpeg.addEventListener('error',()=>{
      if(disposed)return;
      mjpeg.hidden=true;image.style.display='';error.textContent='Live non disponibile · nuova prova…';error.hidden=false;
      clearTimeout(fallbackTimer);fallbackTimer=setTimeout(()=>{mjpeg.removeAttribute('src');startMjpegFallback('Riconnessione')},3000);
    });
    let player;
    player=new MsePlayer(video, cam.id, message => {
      player.stop();
      startMjpegFallback(message);
    }, {sub:true});
    players.push({tile,stop(){
      disposed=true; clearTimeout(fallbackTimer); mjpeg.removeAttribute('src'); player.stop();
    }}); player.start();
    video.addEventListener('playing',()=>{mjpeg.hidden=true;mjpeg.removeAttribute('src');video.style.display='';error.hidden=true;error.textContent=''});
  }
  }
  const shade=document.createElement('div'); shade.className='tile-shade';
  const name=document.createElement('span'); name.textContent=cam.name; shade.append(name);
  const badge=document.createElement('span'); badge.className='badge'; badge.textContent=offline?'OFFLINE':live?'LIVE':'ANTEPRIMA'; shade.append(badge);
  tile.append(shade);
  if (cam.recording && !offline) { const rec=document.createElement('span'); rec.className='badge rec'; rec.textContent='● REC'; rec.style.cssText='position:absolute;top:12px;right:12px'; tile.append(rec); }
  tile.tabIndex=0;tile.setAttribute('role','button');tile.setAttribute('aria-label',(reorderMode?'Sposta ':'Apri ')+cam.name);
  tile.draggable = reorderMode;
  if (moveSource === cam.id) tile.classList.add('move-source');
  tile.addEventListener('click', () => chooseLiveTile(cam.id));
  tile.addEventListener('keydown', event => {if(event.key==='Enter'||event.key===' '){event.preventDefault();chooseLiveTile(cam.id)}});
  tile.addEventListener('dragstart', event => {if(!reorderMode||savingOrder){event.preventDefault();return}moveSource=cam.id;event.dataTransfer.setData('text/plain',cam.id);event.dataTransfer.effectAllowed='move';tile.classList.add('move-source')});
  tile.addEventListener('dragover', event => {if(reorderMode){event.preventDefault();tile.classList.add('move-target')}});
  tile.addEventListener('dragleave', () => tile.classList.remove('move-target'));
  tile.addEventListener('drop', event => {if(!reorderMode)return;event.preventDefault();tile.classList.remove('move-target');const from=event.dataTransfer.getData('text/plain');if(from&&from!==cam.id)moveSelectedCamera(from,cam.id)});
  tile.addEventListener('dragend', () => {for(const item of document.querySelectorAll('#camera-grid .tile'))item.classList.remove('move-target')});
  return tile;
}
function refreshTileStatus(grid, cameras) {
  const cams = new Map(cameras.map(c=>[c.id,c]));
  for(const old of grid.querySelectorAll('.tile[data-id]')){
    const cam=cams.get(old.dataset.id);
    if(!cam || old.dataset.offline===String(cam.online===false))continue;
    // Do not move or detach any healthy video node on an online/offline edge.
    const index=players.findIndex(p=>p.tile===old);
    if(index>=0)players.splice(index,1)[0].stop();
    const tile=makeTile(cam,old.dataset.live==='true');
    tile.style.cssText=old.style.cssText;
    const focused=document.activeElement===old;
    old.replaceWith(tile);
    if(focused)tile.focus({preventScroll:true});
  }
}
function renderLive(force=false) {
  if (!state || page !== 'live') return;
  if (detailCamId) return;
  const cams=orderedLiveCameras();
  $('reorder-button').disabled=cams.length<2&&!reorderMode;
  // nello stato c'è "online" (stabile): "recording" oscilla ogni volta che il registratore riprova una
  // telecamera staccata e farebbe rifare e lampeggiare tutta la griglia
  const signature=JSON.stringify([cams.map(c=>[c.id,c.name]),budget,currentView()]);
  const grid=$('camera-grid');
  if (!force && signature===visibleIds) {
    refreshTileStatus(grid,state.cameras);
    return;
  }
  visibleIds=signature; stopPlayers();
  grid.replaceChildren();
  $('empty-live').hidden=cams.length>0; grid.hidden=cams.length===0;
  if (!cams.length) return;
  const view=mainLiveView(cams);
  if (view) { renderViewGrid(grid, view); return; }
  let offset=0;
  const counts=cameraRows(cams.length),columns=Math.max(...counts);
  for (const count of counts) {
    const row=document.createElement('div'); row.className='grid-row';
    for (let i=0;i<count;i++) { const cam=cams[offset];const tile=makeTile(cam,offset<budget);tile.style.flexBasis=`calc((100% - ${(columns-1)*5}px) / ${columns})`;row.append(tile);offset++; }
    grid.append(row);
  }
}

function detailStatus(message) {
  $('detail-status').textContent=message;
  $('detail-status').hidden=!message;
}
function clampDetailPan(){
  const stage=$('detail-stage');
  if(!stage)return;
  const rect=stage.getBoundingClientRect();
  const maxX=Math.max(0,(detailZoom-1)*rect.width/2);
  const maxY=Math.max(0,(detailZoom-1)*rect.height/2);
  detailPanX=Math.max(-maxX,Math.min(maxX,detailPanX));
  detailPanY=Math.max(-maxY,Math.min(maxY,detailPanY));
}
function applyDetailTransform(){
  const transform=`translate3d(${detailPanX}px,${detailPanY}px,0) scale(${detailZoom})`;
  $('detail-video').style.transform=transform;
  $('detail-snapshot').style.transform=transform;
  $('detail-zoom-out').disabled=detailZoom<=1;
  $('detail-zoom-in').disabled=detailZoom>=4;
}
function setDetailZoom(value){
  detailZoom=Math.max(1,Math.min(4,value));
  clampDetailPan();
  applyDetailTransform();
}
function resetDetailView(){
  detailZoom=1;detailPanX=0;detailPanY=0;detailPointers.clear();detailPanStart=null;
  applyDetailTransform();
}
function detailDistance(){
  const points=[...detailPointers.values()];
  if(points.length<2)return 0;
  return Math.hypot(points[0].x-points[1].x,points[0].y-points[1].y);
}
function updateDetailAudioButton() {
  const button=$('detail-audio');
  button.disabled=!detailAudioAvailable;
  button.textContent=!detailAudioChecked?'🔇 Audio in attesa':detailAudioAvailable?(detailAudioOn?'🔊 Audio attivo':'🔇 Attiva audio'):'🔇 Audio non disponibile';
  button.setAttribute('aria-pressed',String(detailAudioOn));
}
let previewJob=null;
function stopPreview(){
  const job=previewJob;
  if(!job)return;
  previewJob=null;
  clearTimeout(job.timer);
  job.controller.abort();
  if(job.url)URL.revokeObjectURL(job.url);
}
function startPreview(id){
  stopPreview();
  const image=$('detail-snapshot');
  image.removeAttribute('src');
  const job=previewJob={controller:new AbortController()};
  const tick=async()=>{
    if(previewJob!==job || detailCamId!==id)return;
    try {
      const res=await fetch(apiUrl('api/preview/'+encodeURIComponent(id)),{cache:'no-store',signal:job.controller.signal});
      if(!res.ok)throw Error();
      const blob=await res.blob();
      if(previewJob!==job || detailCamId!==id)return;
      const old=job.url;
      image.src=job.url=URL.createObjectURL(blob);
      if(old)URL.revokeObjectURL(old);
      job.timer=setTimeout(tick,320);
    }catch{
      if(previewJob!==job || detailCamId!==id)return;
      image.src=apiUrl('api/snapshot/'+encodeURIComponent(id)+'?t='+Date.now());
      job.timer=setTimeout(tick,1800);
    }
  };
  tick();
}
function startDetailStream(id, withAudio) {
  if(detailCamId!==id)return;
  clearTimeout(detailRetryTimer);
  if(detailPlayer){detailPlayer.stop();detailPlayer=null}
  const video=$('detail-video');
  if(!previewJob)startPreview(id);
  video.pause();video.removeAttribute('src');video.load();video.style.opacity='0';video.muted=true;
  const player=new MsePlayer(video,id,message=>{
    if(detailCamId!==id||detailPlayer!==player)return;
    if(withAudio){
      detailAudioAvailable=false;detailAudioChecked=true;updateDetailAudioButton();
      detailStatus('Audio non compatibile; avvio il video…');
      startDetailStream(id,false);
      return;
    }
    video.style.opacity='0';detailStatus(message);
    clearTimeout(detailRetryTimer);
    // Un distacco momentaneo di go2rtc/HA non deve lasciare la camera grande
    // ferma su una foto: ricollega il live in modo trasparente.
    detailRetryTimer=setTimeout(()=>{if(detailCamId===id)startDetailStream(id,true)},1500);
  },{audio:withAudio,autoReconnect:false,onMime:mime=>{
    if(detailCamId!==id||detailPlayer!==player)return;
    detailAudioChecked=true;
    detailAudioAvailable=withAudio&&/(?:mp4a\.40\.|flac|opus)/i.test(mime);
    video.muted=!(detailAudioOn&&detailAudioAvailable);
    updateDetailAudioButton();
  },onAutoplayBlocked:()=>{
    if(detailCamId!==id||detailPlayer!==player)return;
    video.muted=true;detailAudioOn=false;updateDetailAudioButton();
    video.play().then(()=>{if(detailPlayer===player)detailStatus('Tocca Attiva audio per ascoltare')})
      .catch(()=>{if(detailPlayer===player)detailStatus('Tocca il video per avviare la riproduzione')});
  }});
  detailPlayer=player;
  player.start();
}
function loadDetailCamera(id) {
  const cam=detailCams.find(item=>item.id===id);
  if(!cam)return;
  detailAudioOn=detailCamId===null||detailAudioOn;detailCamId=id;detailAudioAvailable=false;detailAudioChecked=false;updateDetailAudioButton();
  clearTimeout(detailRetryTimer);resetDetailView();
  $('detail-name').textContent=cam.name;
  $('camera-detail').setAttribute('aria-label','Telecamera '+cam.name);
  $('detail-counter').textContent=(detailCams.indexOf(cam)+1)+' / '+detailCams.length;
  $('detail-rec').hidden=!cam.recording;
  $('detail-prev').disabled=detailCams.length<2;$('detail-next').disabled=detailCams.length<2;
  const snapshot=$('detail-snapshot');
  stopPreview();
  if(cam.online===false){
    // staccata: avviso chiaro, senza richieste di live e istantanee destinate a fallire
    if(detailPlayer){detailPlayer.stop();detailPlayer=null}
    const video=$('detail-video');video.pause();video.removeAttribute('src');video.load();video.style.opacity='0';
    snapshot.removeAttribute('src');snapshot.hidden=true;
    for(const id of ['detail-ptz-toggle','detail-light','detail-siren','detail-settings'])$(id).hidden=true;
    $('detail-ptz').hidden=true;
    detailStatus('Telecamera offline');
    return;
  }
  snapshot.hidden=false;
  detailStatus('Collegamento al video…');
  startDetailStream(id,true);
  $('detail-ptz').hidden=true;$('detail-ptz-toggle').setAttribute('aria-pressed','false');
  loadDetailQuick(id);
}
let detailQuick=null,ptzActive='';
function camApi(path,cid,params=''){return 'api/cam/'+path+'?cam='+encodeURIComponent(cid)+(params?'&'+params:'')}
function renderDetailQuick(){
  const q=detailQuick||{};
  $('detail-ptz-toggle').hidden=!q.ptz;$('detail-light').hidden=!q.light;$('detail-siren').hidden=!q.siren;$('detail-settings').hidden=!detailQuick;
  $('detail-light').textContent=q.lightOn?'💡 Faretto acceso':'💡 Faretto';$('detail-light').setAttribute('aria-pressed',String(!!q.lightOn));
  $('detail-siren').textContent=q.sirenOn?'🚨 Sirena attiva':'🚨 Sirena';
  if(!q.ptz){$('detail-ptz').hidden=true;$('detail-ptz-toggle').setAttribute('aria-pressed','false')}
}
async function loadDetailQuick(id){
  detailQuick=null;renderDetailQuick();
  try{const q=await request(camApi('controls',id));if(detailCamId===id){detailQuick=q;renderDetailQuick()}}catch{}
}
// I comandi PTZ partono in fila: lo stop non può mai superare l'avvio (prima, con un tocco breve,
// lo stop arrivava prima e la camera continuava a girare). Un tocco breve = piccolo passo.
let ptzQueue=Promise.resolve(),ptzStartedAt=0;
function ptzMove(dir,action){
  const cam=detailCamId;if(!cam)return ptzQueue;
  ptzQueue=ptzQueue.then(async()=>{
    if(action==='stop'){const held=Date.now()-ptzStartedAt;if(held<250)await new Promise(r=>setTimeout(r,250-held))}
    else ptzStartedAt=Date.now();
    try{await request(camApi('ptz',cam,'dir='+dir+'&action='+action),{method:'POST'})}catch(error){toast(error.message)}
  });
  return ptzQueue;
}
async function toggleDetailLight(){
  if(!detailCamId)return;const id=detailCamId,on=!(detailQuick&&detailQuick.lightOn);
  $('detail-light').disabled=true;
  try{await request(camApi('light',id,'on='+(on?1:0)),{method:'POST'});toast(on?'Faretto acceso':'Faretto spento');if(detailQuick)detailQuick.lightOn=on;renderDetailQuick();loadDetailQuick(id)}catch(error){toast(error.message)}
  $('detail-light').disabled=false;
}
async function detailSiren(){
  if(!detailCamId)return;const id=detailCamId,on=!(detailQuick&&detailQuick.sirenOn);
  if(on&&!confirm('Far suonare la sirena della telecamera? Suona davvero.'))return;
  try{await request(camApi('siren',id,'on='+(on?1:0)),{method:'POST'});toast(on?'Sirena attivata':'Sirena spenta');if(detailQuick)detailQuick.sirenOn=on;renderDetailQuick()}catch(error){toast(error.message)}
}
let camsetBusy='';
function camsetTitle(o){o=String(o||'').replace(/_/g,' ');return o.charAt(0).toUpperCase()+o.slice(1)}
function renderCamSettings(cid,data){
  const list=$('camset-list');list.textContent='';
  const items=data.items||[];
  $('camset-hint').textContent=items.length?'Le impostazioni cambiano subito sulla telecamera.':'Home Assistant non offre impostazioni per questa telecamera. Per sirena, faretto e opzioni EZVIZ aggiungi l’integrazione EZVIZ e, se serve, scegli il dispositivo nella scheda della telecamera (Impostazioni).';
  let group='';
  for(const s of items){
    const g=s.category==='diagnostic'?'DIAGNOSTICA':s.group;
    if(g!==group){group=g;const h=document.createElement('h3');h.textContent=g;list.appendChild(h)}
    const row=document.createElement('div');row.className='camset-row';
    const label=document.createElement('span');label.textContent=s.name+(s.available?'':' (non disponibile)');row.appendChild(label);
    const wait=camsetBusy===s.entity;
    if(['switch','siren','light'].includes(s.kind)){
      const sw=document.createElement('input');sw.type='checkbox';sw.checked=s.state==='on';sw.disabled=wait||!s.available;
      sw.addEventListener('change',()=>applyCamSetting(cid,s,sw.checked?'1':'0'));row.appendChild(sw);
    }else if(s.kind==='select'){
      const sel=document.createElement('select');sel.disabled=wait||!s.available;
      for(const o of s.options||[]){const op=document.createElement('option');op.value=o;op.textContent=camsetTitle(o);sel.appendChild(op)}
      sel.value=s.state;sel.addEventListener('change',()=>applyCamSetting(cid,s,sel.value));row.appendChild(sel);
    }else if(s.kind==='number'){
      const n=document.createElement('input');n.type='range';n.min=s.min??0;n.max=s.max??100;n.step=s.step||1;n.value=s.state;n.disabled=wait||!s.available;
      const v=document.createElement('b');v.textContent=s.state+(s.unit?' '+s.unit:'');
      n.addEventListener('input',()=>{v.textContent=n.value+(s.unit?' '+s.unit:'')});
      n.addEventListener('change',()=>applyCamSetting(cid,s,n.value));row.appendChild(n);row.appendChild(v);
    }else if(s.kind==='button'){
      const b=document.createElement('button');b.type='button';b.textContent=wait?'Invio…':'Esegui';b.disabled=wait;
      b.addEventListener('click',()=>{if(confirm(s.name+': inviare il comando alla telecamera?'))applyCamSetting(cid,s,'1')});row.appendChild(b);
    }
    list.appendChild(row);
  }
}
async function applyCamSetting(cid,s,value){
  camsetBusy=s.entity;
  try{const data=await request(camApi('camsettings',cid,'entity='+encodeURIComponent(s.entity)+'&value='+encodeURIComponent(value)),{method:'POST'});camsetBusy='';renderCamSettings(cid,data);if(data.quick&&detailCamId===cid){detailQuick=data.quick;renderDetailQuick()}}
  catch(error){camsetBusy='';toast(error.message);openCamSettings(cid,true)}
}
async function openCamSettings(cid,keep=false){
  const cam=(state&&state.cameras||[]).find(c=>c.id===cid);
  $('camset-title').textContent='Impostazioni · '+(cam?cam.name:'telecamera');
  if(!keep){$('camset-list').textContent='';$('camset-hint').textContent='Carico le impostazioni da Home Assistant…'}
  if(!$('camset-dialog').open)$('camset-dialog').showModal();
  try{renderCamSettings(cid,await request(camApi('camsettings',cid)))}catch(error){$('camset-hint').textContent=error.message}
}
function openCameraDetail(id) {
  if(!state||page!=='live')return;
  detailCams=state.cameras.filter(cam=>cam.selected&&cam.has_source).slice(0,16);
  if(!detailCams.some(cam=>cam.id===id))return;
  stopPlayers();
  $('camera-detail').hidden=false;
  for(const area of ['live-page','topbar','sidebar','mobile-nav'])$(area).inert=true;
  loadDetailCamera(id);
  $('detail-close').focus();
}
function closeCameraDetail(resume=true) {
  if(!detailCamId)return;
  stopPreview();
  clearTimeout(detailRetryTimer);
  const oldId=detailCamId;
  if(document.fullscreenElement=== $('camera-detail'))document.exitFullscreen().catch(()=>{});
  if(detailPlayer){detailPlayer.stop();detailPlayer=null}
  const video=$('detail-video');video.pause();video.removeAttribute('src');video.load();
  $('camera-detail').hidden=true;
  for(const area of ['live-page','topbar','sidebar','mobile-nav'])$(area).inert=false;
  detailCamId=null;detailCams=[];detailAudioAvailable=false;detailAudioChecked=false;detailAudioOn=false;
  if(resume&&page==='live'){
    renderLive(true);
    const tile=[...document.querySelectorAll('#camera-grid .tile')].find(el=>el.dataset.id===oldId);
    if(tile)tile.focus();
  }
}
function changeDetailCamera(step) {
  if(!detailCamId||detailCams.length<2)return;
  const index=detailCams.findIndex(cam=>cam.id===detailCamId);
  loadDetailCamera(detailCams[(index+step+detailCams.length)%detailCams.length].id);
}

class MsePlayer {
  constructor(video,id,onError,options={}) { this.video=video;this.id=id;this.onError=onError;this.options=options;this.queue=[];this.closed=false;this.started=false;this.lastData=Date.now();this.lastVideoTime=-1;this.lastVideoProgress=Date.now();this.retryTimer=0;this.retryCount=0; }
  start() {
    if (this.closed||this.ws) return;
    if (!window.MediaSource) { this.onError('Anteprima disponibile'); return; }
    this.lastData=Date.now();this.lastVideoProgress=Date.now();this.lastVideoTime=-1;this.queue=[];this.started=false;
    const videoCodecs=['avc1.640029','avc1.64002A','avc1.640033','avc1.42E01E','hvc1.1.6.L153.B0'];
    const audioCodecs=this.options.audio?['mp4a.40.2','mp4a.40.5','flac','opus']:[];
    const codecs=videoCodecs.concat(audioCodecs).filter(c=>{try{return MediaSource.isTypeSupported('video/mp4; codecs="'+c+'"')}catch{return false}}).join(',');
    const url=new URL(apiUrl('api/live/'+encodeURIComponent(this.id)),location.origin); url.protocol=location.protocol==='https:'?'wss:':'ws:';
    if(this.options.sub)url.searchParams.set('sub','1');
    if(this.options.audio)url.searchParams.set('audio','1');
    const ws=new WebSocket(url); this.ws=ws; ws.binaryType='arraybuffer';
    ws.onopen=()=>ws.send(JSON.stringify({type:'mse',value:codecs}));
    ws.onmessage=event=>{
      if (this.closed || this.ws!==ws) return;
      this.lastData=Date.now();
      if (typeof event.data==='string') { let message;try{message=JSON.parse(event.data)}catch{return} if(message.type==='mse'){if(this.options.onMime)this.options.onMime(message.value);this.setup(message.value)}else if(message.type==='error')this.fail('Video non disponibile');return; }
      if(this.queue.length>=120||this.queue.reduce((n,q)=>n+q.length,event.data.byteLength)>8388608){
        this.fail('Buffer live pieno');return;
      }
      this.queue.push(new Uint8Array(event.data));this.flush();
    };
    ws.onerror=()=>{if(this.ws===ws&&!this.closed)this.fail('Live non raggiungibile')};
    ws.onclose=()=>{if(this.ws===ws){this.ws=null;if(!this.closed)this.fail('Live interrotto')}};
    this.watch=setInterval(()=>{
      if(this.closed)return;
      const now=Date.now(),current=this.video.currentTime;
      if(this.started&&Number.isFinite(current)&&current>this.lastVideoTime+0.03){this.lastVideoTime=current;this.lastVideoProgress=now;this.retryCount=0;}
      if(now-this.lastData>10000||(!this.started&&now-this.lastVideoProgress>15000)||(this.options.autoReconnect!==false&&this.started&&now-this.lastVideoProgress>7500))this.fail('Il live è fermo');
    },3000);
  }
  fail(message) {
    if(this.closed)return;
    this.onError(message);
    if(this.options.autoReconnect===false||this.retryTimer)return;
    this.resetConnection();
    const delay=Math.min(30000,1500*Math.pow(2,Math.min(this.retryCount,4)));this.retryCount=Math.min(this.retryCount+1,5);
    this.retryTimer=setTimeout(()=>{this.retryTimer=0;if(!this.closed)this.start()},delay);
  }
  resetConnection() {
    clearInterval(this.watch);this.watch=0;
    const ws=this.ws;this.ws=null;if(ws)ws.close();
    this.sb=null;this.ms=null;this.queue=[];this.started=false;
    if(this.objectURL){URL.revokeObjectURL(this.objectURL);this.objectURL='';}
  }
  setup(mime) {
    try {
      this.ms=new MediaSource(); const objectURL=URL.createObjectURL(this.ms); this.objectURL=objectURL;this.video.src=objectURL;
      this.ms.addEventListener('sourceopen',()=>{if(this.closed||this.objectURL!==objectURL)return;try{const sb=this.sb=this.ms.addSourceBuffer(mime);sb.addEventListener('error',()=>{if(this.sb===sb)this.fail('Errore video')});sb.addEventListener('updateend',()=>{if(this.sb===sb)this.updated()});this.flush()}catch{this.fail('Codec non supportato sul dispositivo')}});
    } catch { this.fail('Video non supportato'); }
  }
  flush() {
    if(!this.sb||this.sb.updating||!this.queue.length||this.closed)return;
    let total=0;for(const q of this.queue)total+=q.length;
    const data=new Uint8Array(total);let at=0;for(const q of this.queue){data.set(q,at);at+=q.length}this.queue=[];
    try{this.sb.appendBuffer(data)}catch{try{const b=this.sb.buffered;if(b.length)this.sb.remove(b.start(0),Math.max(b.start(0),b.end(b.length-1)-3))}catch{}this.queue.unshift(data)}
  }
  updated() {
    if(this.closed||!this.sb)return;
    try{const b=this.sb.buffered;if(b.length){const start=b.start(0),end=b.end(b.length-1);if(!this.started&&end>start){this.started=true;this.video.currentTime=Math.max(start,end-1.1);this.video.play().catch(()=>{if(this.options.onAutoplayBlocked)this.options.onAutoplayBlocked()})}if(end-this.video.currentTime>4)this.video.currentTime=end-1.1;if(end-start>30){this.sb.remove(start,end-15);return}}}catch{}
    this.flush();
  }
  stop() {this.closed=true;clearTimeout(this.retryTimer);this.retryTimer=0;this.resetConnection();if(this.video)this.video.pause()}
}

async function update() {
  try {
    const firstLoad=!state;
    state=await request('api/status');
    const eventSelect=$('events-cam'),eventCam=eventSelect.value;
    eventSelect.replaceChildren();
    const allOption=document.createElement('option');allOption.value='';allOption.textContent='Tutte';eventSelect.append(allOption);
    for(const cam of state.cameras.filter(item=>item.has_source)){const option=document.createElement('option');option.value=cam.id;option.textContent=cam.name;eventSelect.append(option)}
    if([...eventSelect.options].some(option=>option.value===eventCam))eventSelect.value=eventCam;
    document.body.classList.toggle('hide-camera-name',state.show_names===false);
    $('ha-dot').classList.toggle('ok',!state.ha_error);
    $('ha-label').textContent=state.ha_error?'Home Assistant non disponibile':'Home Assistant collegato';
    if(page==='settings'){renderSettings();loadAISettings()}
    if(page==='live')renderLive();
    if(page==='recordings'){renderRecordingProtection();if(firstLoad)loadRecordings()}
  } catch(error) { toast('Servizio non disponibile: '+error.message); }
}
function renderSettings() {
  if(!state)return;
  $('ha-error').hidden=!state.ha_error;$('ha-error').textContent=state.ha_error||'';
  $('source-error').hidden=!state.source_error;$('source-error').textContent=state.source_error||'';
  $('video-error').hidden=state.relay&&state.ffmpeg&&!state.memory_paused;$('video-error').textContent=!state.relay?'Motore video go2rtc non avviato. Controlla il registro dell’app.':!state.ffmpeg?'FFmpeg non disponibile: il live funziona, la registrazione no.':state.memory_paused?'Memoria disponibile bassa: registrazione sospesa per proteggere Home Assistant.':'';
  $('cam-count').textContent=state.cameras.filter(c=>c.has_source).length+' / '+state.max_cameras;
  $('metric-cameras').textContent=state.cameras.filter(c=>c.has_source).length+' / '+state.max_cameras;
  $('metric-cameras-detail').textContent=state.cameras.filter(c=>c.selected&&c.has_source).length+' nella vista Principale';
  $('metric-recording').textContent=state.cameras.filter(c=>c.recording).length;
  $('metric-storage').textContent=state.storage.ready?'Pronto':'Non pronto';
  $('metric-storage-detail').textContent=state.storage.ready?`${state.storage.free_gb} GB liberi`:state.storage.message;
  $('metric-memory').textContent=state.memory_available_mb==null?'—':Math.round(state.memory_available_mb)+' MB';
  $('metric-memory-detail').textContent=state.memory_paused?'Registrazione sospesa per memoria bassa':'Memoria disponibile sul dispositivo';
  $('metric-app-disk').textContent=state.storage.used_gb==null?'—':state.storage.used_gb+' GB';
  $('metric-app-disk-detail').textContent=state.storage.total_gb==null?'Solo registrazioni':`Disco ${state.storage.total_gb} GB · riserva ${state.storage.reserve_gb} GB`;
  $('metric-app-ram').textContent=state.app_memory_mb==null?'—':state.app_memory_mb+' MB';
  $('metric-app-cpu').textContent=state.app_cpu_percent==null?'—':state.app_cpu_percent+'%';
  $('app-version').textContent=`${state.name} · versione ${state.version}`;
  const list=$('camera-list');list.replaceChildren();
  if(!state.cameras.length){const p=document.createElement('p');p.className='muted';p.style.gridColumn='1 / -1';p.textContent='Nessuna telecamera ONVIF trovata. Aggiungila prima in Impostazioni → Dispositivi e servizi di Home Assistant.';list.append(p)}
  for(const cam of state.cameras){
    const card=document.createElement('div');card.className='camera-item';
    const head=document.createElement('div');head.className='camera-item-head';
    const name=document.createElement('strong');name.textContent=cam.name;head.append(name);
    const mark=document.createElement('span');mark.className='state'+(cam.has_source?' ok':'');mark.textContent=cam.has_source?'● ONVIF pronto':'○ ONVIF non disponibile';head.append(mark);card.append(head);
    const info=document.createElement('small');info.textContent=cam.entity_id;card.append(info);
    const bottom=document.createElement('div');bottom.className='camera-item-bottom';
    const detail=document.createElement('span');detail.className='muted';detail.textContent=cam.mode==='continuous'?'Registrazione continua':cam.mode==='motion'?'Registrazione al movimento':'Solo visione';bottom.append(detail);
    const button=document.createElement('button');button.textContent='Configura';button.addEventListener('click',()=>openCamera(cam));bottom.append(button);card.append(bottom);list.append(card);
    if(cam.recorded_audio===false){const warning=document.createElement('small');warning.className='state';warning.textContent='Audio assente nel flusso ONVIF: attiva il microfono della telecamera e il profilo ONVIF con audio.';card.append(warning)}
    if(cam.recorded_audio===true){const audio=document.createElement('small');audio.className='state ok';audio.textContent='Audio incluso nelle registrazioni';card.append(audio)}
    if(cam.record_starting||cam.last_clip){
      const clip=document.createElement('small');clip.className='state'+(cam.recording?' ok':'');
      clip.textContent=(cam.record_starting?'Verifica del primo video…':'Ultimo video verificato · '+cam.last_clip.slice(0,10)+' '+cam.last_clip.slice(11,19).replace(/-/g,':'))+(cam.record_fallback?' · Profilo secondario temporaneo':'');
      card.append(clip);
    }
    if(cam.record_error){const warning=document.createElement('small');warning.className='state';warning.textContent=cam.record_error;card.append(warning)}
  }
  if(!storageDirty){$('storage-path').value=state.storage.path||'';$('retention-days').value=state.retention_days;$('max-gb').value=state.max_gb}
  $('storage-pill').textContent=state.storage.ready?'● Disco pronto':'● Disco non pronto';$('storage-pill').classList.toggle('ok',state.storage.ready);
  $('storage-message').textContent=state.storage.ready?`Spazio libero: ${state.storage.free_gb} GB · usato dalle registrazioni: ${state.storage.used_gb} GB`:state.storage.message;
  renderProtectedDays();
  $('client-key').textContent=state.client_key;
  $('settings-live-budget').value=String(budget);
  $('show-camera-names').checked=state.show_names!==false;
}
let speakerTarget=null, lanTarget=null, bootCheck=false;
function resetLan(){
  lanTarget=null;
  bootCheck=false;
  $('lan-boot').hidden=true;
  $('lan-edit').hidden=$('speaker-aac').hidden=$('lan-check').hidden=$('lan-volume').disabled=true;
  $('lan-check-info').textContent='';
  $('lan-pause').hidden=$('speaker-measured').hidden=$('lan-pause-no').hidden=$('lan-pause-yes').hidden=true;
}
async function checkLan(write){
  const cam=selectedCam, input=$('lan-volume'), prev=lanTarget;
  if(!cam||$('speaker-lan').disabled||$('speaker-test').disabled)return;
  if(write&&(!prev||prev.cam!==cam||!input.value||!input.reportValidity()||Number(input.value)===prev.level))return;
  const args=write?'previous='+prev.level+'&level='+Number(input.value):'';
  resetLan();resetSpeakerChoice();
  $('speaker-lan').disabled=true;
  $('lan-status').textContent=write?'Modifica e rilettura in corso…':'Controllo locale senza riprodurre suoni…';
  try{
    const d=await request(camApi('speaker-lan',cam.id,args),{method:'POST',headers:{'X-EAC-Control':'speaker-lan'}});
    if(cam!==selectedCam)return;
    if(d.level==null){
      $('lan-status').textContent=d.state==='closed'?'La telecamera rifiuta il collegamento EZVIZ LAN.':
        d.state==='timeout'?'EZVIZ LAN non ha risposto in tempo.':'La telecamera non ha comunicato il livello EZVIZ LAN.';
      return;
    }
    $('lan-status').textContent='Altoparlante EZVIZ LAN '+d.level+' su 100'+(d.confirmed?' · modifica confermata':'');
    $('lan-check').hidden=$('speaker-aac').hidden=$('speaker-measured').hidden=false;
    if(d.writable){
      lanTarget={cam,level:d.level};
      input.value=d.level||'';
      $('lan-edit').hidden=input.disabled=false;
      input.required=false;
    }
  }catch(e){if(cam===selectedCam)$('lan-status').textContent=e.message}
  finally{$('speaker-lan').disabled=false}
}
$('speaker-lan').addEventListener('click',()=>checkLan(false));
$('lan-save').addEventListener('click',()=>checkLan(true));
$('lan-check').addEventListener('click',async ()=>{
  const cam=selectedCam;
  if(!cam||$('speaker-test').disabled)return;
  resetSpeakerChoice();
  $('lan-check').disabled=true;
  $('lan-check-info').textContent='Verifica della chiamata con silenzio digitale…';
  try{
    const d=await request(camApi('speaker-lan',cam.id,'check=voice'),{method:'POST',headers:{'X-EAC-Control':'speaker-lan'}});
    if(cam!==selectedCam)return;
    $('lan-check-info').textContent='Voce LAN · '+d.message;
    $('speaker-measured').hidden=$('speaker-aac').hidden=!d.ready;
    $('lan-pause').hidden=$('lan-boot').hidden=d.ready;
  }catch(e){if(cam===selectedCam)$('lan-check-info').textContent=e.message}
  finally{$('lan-check').disabled=false}
});
function resetSpeakerChoice(){
  speakerTarget=null;
  $('speaker-cancel').hidden=$('speaker-confirm').hidden=true;
}
let outputState=null;
function resetOutput(){
  outputState=null;
  $('speaker-level-controls').hidden=true;
  $('speaker-level').disabled=true;
}
$('speaker-level-save').addEventListener('click',async ()=>{
  const target=outputState, field=$('speaker-level');
  if(!target||target.cam!==selectedCam||!field.checkValidity())return;
  const level=field.valueAsNumber;
  if(!Number.isInteger(level)||level===target.previous)return;
  const button=$('speaker-level-save');
  button.disabled=field.disabled=$('speaker-check').disabled=true;
  try{
    const out=await request(camApi('speaker-level',target.cam.id,'previous='+target.previous+'&level='+level),
       {method:'POST',headers:{'X-EAC-Control':'speaker-level'}});
    if(outputState!==target)return;
    target.previous=out.level;
    $('speaker-info').textContent='Livello riletto dalla telecamera '+out.level+' (da '+field.min+' a '+field.max+').';
  }catch(e){if(outputState===target){resetOutput();$('speaker-info').textContent=e.message}}
  finally{button.disabled=$('speaker-check').disabled=false;if(outputState===target)field.disabled=false}
});
$('speaker-check').addEventListener('click',async ()=>{
  const cam=selectedCam;
  if(!cam||$('speaker-test').disabled)return;
  resetSpeakerChoice();
  resetOutput();
  $('speaker-check').disabled=true;
  $('speaker-info').textContent='Lettura del canale e del volume, senza riprodurre suoni…';
  try{
    const d=await request(camApi('speaker-check',cam.id),{method:'POST',headers:{'X-EAC-Control':'speaker-check'}});
    if(selectedCam!==cam)return;
    $('speaker-test').hidden=!d.codec;
    const items=[d.codec?(d.separate?'Canale separato ':'Canale ')+d.codec.toUpperCase():'Canale di ritorno assente'];
    if(d.secondary)items.push('Profilo secondario');
    const why={access:'accesso rifiutato',timeout:'tempo scaduto',busy:'occupato',describe:'descrizione RTSP rifiutata',
      missing:'sorgente mancante',no_output:'uscita non offerta dalla camera',unavailable:'collegamento non disponibile'};
    (d.channels||[]).forEach((k,i)=>{
      const reason=why[k]||(/^http_\d{3}$/.test(k)?'HTTP '+k.slice(5):'');
      if(reason) items.push(['Principale, ','Secondario, ','ISAPI, '][i]+reason);
    });
    if(d.isapi)items.push('Uscita audio ISAPI');
    if(d.cloud?.mode!=null)items.push(d.cloud.mode===0?'Interfono':'Chiamata vocale');
    if(d.cloud?.voice!=null)items.push('Avviso EZVIZ '+d.cloud.voice+' su 100');
    if(d.cloud?.talk!=null)items.push('Voce EZVIZ '+d.cloud.talk+' su 100');
    if(d.cloud?.state==='unavailable')items.push('Lettura cloud non riuscita');
    if(d.alarm.volume!=null)items.push('Volume allarme EZVIZ '+d.alarm.volume);
    else if(d.cloud?.voice==null&&d.cloud?.state!=='unavailable')items.push('Volume allarme non comunicato da EZVIZ');
    if(d.alarm.duration!=null)items.push('Durata EZVIZ '+d.alarm.duration+' s');
    const out=d.output||{};
    if(out.level!=null)items.push('Uscita audio ONVIF '+out.level);
    if(out.min!=null&&out.max!=null){
      items.push('Scala da '+out.min+' a '+out.max);
      if(out.max>out.min){
        outputState={cam,previous:out.level};
        const field=$('speaker-level');
        field.min=out.min;field.max=out.max;field.value=out.level;field.disabled=false;
        $('speaker-level-controls').hidden=false;
      }
    }
    if(d.output?.direction)items.push('Priorità audio '+d.output.direction);
    if(d.output?.level==null&&!d.output?.direction)items.push('Livello locale non disponibile');
    $('speaker-info').textContent=items.join(' · ');
    if(d.codec&&$('speaker-result').textContent.startsWith('Canale Parla non rilevato'))$('speaker-result').textContent='';
  }catch(e){if(selectedCam===cam)$('speaker-info').textContent=e.message}
  finally{$('speaker-check').disabled=false}
});
$('lan-pause').addEventListener('click',()=>{
  if(!selectedCam)return;
  bootCheck=false;
  resetSpeakerChoice();
  $('lan-pause-no').hidden=$('lan-pause-yes').hidden=false;
  $('lan-check-info').textContent='Sospendere diretta, registrazione e AI su '+selectedCam.name+' per circa 10–20 secondi? La verifica non emette suoni.';
  $('lan-pause-no').focus();
});
$('lan-boot').addEventListener('click',()=>{
  if(!selectedCam)return;
  bootCheck=true;
  resetSpeakerChoice();
  $('lan-pause-no').hidden=$('lan-pause-yes').hidden=false;
  $('lan-check-info').textContent='Per '+selectedCam.name+' la pausa di diretta, AI e registrazione dura fino a 79 secondi. Subito dopo la conferma riavvia la camera da HA. EAC verifica la voce con silenzio digitale e riattiva i flussi automaticamente.';
  $('lan-pause-no').focus();
});
$('lan-pause-no').addEventListener('click',()=>{
  $('lan-pause-no').hidden=$('lan-pause-yes').hidden=true;
  $('lan-check-info').textContent='Pausa annullata.';
});
$('lan-pause-yes').addEventListener('click',async ()=>{
  const cam=selectedCam;
  if(!cam)return;
  const boot=bootCheck;
  $('lan-pause-no').hidden=$('lan-pause-yes').hidden=$('lan-pause').hidden=$('lan-boot').hidden=true;
  $('lan-check-info').textContent=boot?'Riavvia ora la camera da HA. Verifica automatica in corso…':'Verifica senza flussi in corso…';
  try{
    const headers={'X-EAC-Control':'speaker-pause'};
    if(boot)headers['X-EAC-Confirm']='voice-before-video';
    const d=await request(camApi('speaker-pause',cam.id,boot?'mode=boot':''),{method:'POST',headers});
    if(cam===selectedCam)$('lan-check-info').textContent=d.message;
  }catch(e){if(cam===selectedCam)$('lan-check-info').textContent=e.message}
});
for(const [id,route,title] of [['speaker-measured','measured','voce locale con controllo delle frequenze del microfono, senza salvare audio'],['speaker-test','talk','ritorno ONVIF'],['speaker-native','native','sirena EZVIZ senza Parla'],['speaker-aac','lan','voce locale EZVIZ senza sirena']]){
  $(id).addEventListener('click',()=>{
    if(!selectedCam||$('speaker-test').disabled)return;
    speakerTarget={cam:selectedCam,route};
    $('speaker-result').textContent='Far suonare solo '+selectedCam.name+' per 3 secondi tramite '+title+'?'+
      (route==='native'?' Lo stop via cloud può ritardare.':'');
    $('speaker-cancel').hidden=$('speaker-confirm').hidden=false;
    $('speaker-cancel').focus();
  });
}
$('speaker-cancel').addEventListener('click',()=>{resetSpeakerChoice();$('speaker-result').textContent='Prova annullata.'});
$('speaker-confirm').addEventListener('click',async ()=>{
  const {cam,route}=speakerTarget||{};
  resetSpeakerChoice();
  if(!cam||cam!==selectedCam||$('speaker-test').disabled)return;
  $('speaker-test').disabled=$('speaker-aac').disabled=$('speaker-native').disabled=$('speaker-check').disabled=true;
  $('speaker-result').textContent='Invio della prova sonora…';
  try{
    const result=await request(camApi('speaker-test',cam.id,'route='+route),{method:'POST',headers:{'X-EAC-Control':'speaker-test'}});
    if(selectedCam===cam)$('speaker-result').textContent='Prova terminata. '+(result.status||'Comando inviato')+'. Verifica il suono sul posto.';
  }catch(e){if(selectedCam===cam)$('speaker-result').textContent=e.message}
  finally{$('speaker-test').disabled=$('speaker-aac').disabled=$('speaker-native').disabled=$('speaker-check').disabled=false}
});
function openCamera(cam) {
  resetOutput();resetSpeakerChoice();resetLan();
  $('speaker-lan').hidden=$('speaker-native').hidden=true;$('lan-status').textContent='';
  $('speaker-test').hidden=true;$('speaker-result').textContent='';$('speaker-info').textContent='';
  selectedCam=cam;$('dialog-title').textContent=cam.name;$('dialog-entity').textContent=cam.entity_id;
  $('cam-name').value=cam.name;$('cam-mode').value=cam.mode;
  $('cam-selected').checked=cam.selected;
  loadEzvizChoice(cam);
  $('source-hint').textContent=cam.has_source?'Il profilo video arriva dall’integrazione ONVIF di Home Assistant.':'Flusso non disponibile: controlla la telecamera nell’integrazione ONVIF di Home Assistant.';
  $('camera-dialog').showModal();
}
async function loadEzvizChoice(cam){
  const sel=$('cam-ezviz'),hint=$('cam-ezviz-hint');
  sel.length=2;sel.value='';hint.textContent='Ricerca dei dispositivi EZVIZ di Home Assistant…';
  try{const d=await request('api/ezviz');
    for(const dev of d.devices){const o=document.createElement('option');o.value=dev.id;o.textContent=dev.name+(dev.model?' · '+dev.model:'')+(dev.serial?' · '+dev.serial:'');sel.appendChild(o)}
    if(selectedCam!==cam)return;
    const c=d.cameras[cam.id]||{};sel.value=c.choice||'';
    $('speaker-test').hidden=!c.talk;
    $('speaker-native').hidden=!c.siren;
    $('speaker-lan').hidden=!c.device||!c.siren;
    $('speaker-result').textContent=c.speaker||(c.talk?'Canale Parla rilevato. Suono da verificare sul posto.':'Ritorno ONVIF da verificare. Per la voce locale usa Leggi volume EZVIZ LAN.');
    const dev=d.devices.find(x=>x.id===c.device);
    const parts=[c.siren&&'sirena',c.light&&'faretto',c.ptz&&'PTZ',c.talk&&'parla'].filter(Boolean);
    hint.textContent=!d.devices.length?'Nessun account EZVIZ in Home Assistant: aggiungi l’integrazione EZVIZ per sirena, faretto e PTZ nelle app.':
      (dev?'Collegata a '+dev.name+'. ':'Nessun dispositivo EZVIZ abbinato. ')+(parts.length?'Tasti nelle app: '+parts.join(', ')+'. ':'')+(c.settings?c.settings+' impostazioni disponibili nelle app.':'');
  }catch(error){hint.textContent=error.message}
}
async function saveCamera(event) {
  event.preventDefault();if(!selectedCam)return;
  const body={name:$('cam-name').value,mode:$('cam-mode').value,selected:$('cam-selected').checked,ezviz_device:$('cam-ezviz').value};
  try{await request('api/cameras/'+encodeURIComponent(selectedCam.id),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});$('camera-dialog').close();toast('Telecamera salvata');await update()}catch(error){toast(error.message)}
}
async function saveStorage(event) {
  event.preventDefault();
  const body={path:$('storage-path').value.trim(),retention_days:Number($('retention-days').value),max_gb:Number($('max-gb').value)};
  try{await request('api/storage',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});storageDirty=false;toast('Archivio pronto');await update()}catch(error){toast(error.message)}
}
function renderRecordingProtection(){
  const cid=$('record-cam').value,day=$('record-day').value;
  const active=!!(cid&&day&&(state?.protected_recordings?.[cid]||[]).includes(day));
  const button=$('record-protect');button.disabled=!cid||!day;
  button.textContent=active?'✓ Giorno protetto · togli protezione':'Proteggi questo giorno';
  button.setAttribute('aria-pressed',String(active));
}
function renderProtectedDays(){
  const list=$('protected-days-list');list.replaceChildren();
  const entries=Object.entries(state?.protected_recordings||{}).flatMap(([cid,days])=>days.map(day=>({cid,day})));
  if(!entries.length){const empty=document.createElement('p');empty.className='muted';empty.textContent='Nessun giorno protetto.';list.append(empty);return}
  for(const item of entries){
    const row=document.createElement('div');row.className='camera-item';
    const name=state.cameras.find(cam=>cam.id===item.cid)?.name||item.cid;
    const label=document.createElement('strong');label.textContent=name+' · '+item.day;row.append(label);
    const button=document.createElement('button');button.type='button';button.textContent='Togli protezione';
    button.addEventListener('click',()=>saveRecordingProtection(item.cid,item.day,false));row.append(button);list.append(row);
  }
}
async function saveRecordingProtection(cid,day,protectedDay){
  try{
    const result=await request('api/recordings/protection',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({cam:cid,day,protected:protectedDay})});
    state.protected_recordings=result.protected_recordings;
    renderRecordingProtection();renderProtectedDays();
    toast(protectedDay?'Filmati del giorno protetti dalla pulizia automatica':'Protezione rimossa');
  }catch(error){toast(error.message)}
}
function clipClock(segment) {
  const match = /^\d{4}-\d{2}-\d{2}_(\d{2})-(\d{2})-(\d{2})\.mp4$/.exec(segment.name);
  return match ? Number(match[1])*3600+Number(match[2])*60+Number(match[3]) : 0;
}
function clockText(seconds, withSeconds=false) {
  const value=Math.max(0,Math.min(86399,Math.floor(seconds)));
  return String(Math.floor(value/3600)).padStart(2,'0')+':'+String(Math.floor(value%3600/60)).padStart(2,'0')+(withSeconds?':'+String(value%60).padStart(2,'0'):'');
}
function stopRecordingPlayback() {
  hideRecordingPreview();
  if(recordingPreload){recordingPreload.pause();recordingPreload.removeAttribute('src');recordingPreload.load();recordingPreload.remove();recordingPreload=null;recordingPreloadIndex=-1}
  const video=$('playback'); video.pause(); video.removeAttribute('src'); video.load(); video.hidden=true;
  $('player-empty').hidden=false;
  $('player-empty').querySelector('strong').textContent='Pronto per la riproduzione';
  $('player-empty').querySelector('small').textContent='Seleziona un orario sulla barra per iniziare.';
  $('playback-title').textContent='Scegli un orario';
  $('record-time').value='';
  recordingIndex=-1;pendingSeek=0;
  $('timeline-marker').hidden=true;$('timeline-clock').textContent='--:--:--';
  $('record-timeline').setAttribute('aria-valuenow','0');
  $('record-timeline').setAttribute('aria-valuetext','00:00');
  for(const button of $('record-hours').children)button.classList.remove('active');
}
function preloadNextRecording(index){
  if(recordingPreload){recordingPreload.pause();recordingPreload.removeAttribute('src');recordingPreload.load();recordingPreload.remove();recordingPreload=null;recordingPreloadIndex=-1}
  const next=recordingSegments[index+1];if(!next)return;
  const pre=document.createElement('video');pre.preload='auto';pre.muted=true;pre.playsInline=true;pre.src=apiUrl('api/recording/'+encodeURIComponent($('record-cam').value)+'/'+encodeURIComponent(next.name));
  pre.style.cssText='position:fixed;width:2px;height:2px;left:-10px;top:-10px;opacity:.01;pointer-events:none';pre.setAttribute('aria-hidden','true');document.body.append(pre);pre.load();recordingPreload=pre;recordingPreloadIndex=index+1;
}
function showRecordingState(message) {
  recordingSegments=[];recordingEvents=[];recordingNoise=[];stopRecordingPlayback();
  archiveStrip.load([]);
  $('record-count').textContent='Nessun video';
  $('record-summary').textContent=message;
  $('timeline-coverage').replaceChildren();
  $('timeline-events').replaceChildren();
  $('timeline-noise').replaceChildren();
  $('record-hours').replaceChildren();
  $('record-day-label').textContent=$('record-day').value||'Nessuna data';
}
function updatePlaybackPosition(seconds) {
  const at=Math.max(0,Math.min(86399,seconds));
  $('timeline-marker').hidden=false;
  $('timeline-marker').style.left=(at/86400*100)+'%';
  $('timeline-clock').textContent=clockText(at,true);
  if(document.activeElement!==$('record-time'))$('record-time').value=clockText(at,true);
  $('record-timeline').setAttribute('aria-valuenow',String(Math.floor(at/60)));
  $('record-timeline').setAttribute('aria-valuetext',clockText(at));
  const hour=Math.floor(at/3600);
  for(const button of $('record-hours').children)button.classList.toggle('active',Number(button.dataset.hour)===hour);
}
function renderRecordingTimeline() {
  const coverage=$('timeline-coverage');coverage.replaceChildren();
  const hours=$('record-hours');hours.replaceChildren();
  const ticks=$('timeline-ticks');ticks.replaceChildren();
  for(let hour=0;hour<=24;hour+=3){const tick=document.createElement('span');tick.textContent=String(hour).padStart(2,'0')+':00';ticks.append(tick)}
  // Una sola barra per ogni intervallo contiguo, senza coprire i buchi.
  const ranges=[];
  for(const segment of recordingSegments){
    const start=clipClock(segment),end=Math.min(86400,start+Number(segment.dur||0));
    if(end<=start)continue;
    const prev=ranges[ranges.length-1];
    if(prev && start<=prev.end)prev.end=Math.max(prev.end,end);
    else ranges.push({start,end});
  }
  for(const {start,end} of ranges){
    const bar=document.createElement('span');bar.className='timeline-span';
    bar.style.left=(start/86400*100)+'%';bar.style.width=((end-start)/86400*100)+'%';coverage.append(bar);
  }
  const events=$('timeline-events');events.replaceChildren();
  renderNoiseTimeline();
  for(const event of recordingEvents){
    if(!['persona','animale','veicolo'].includes(event.label))continue;
    const at=new Date(event.start),second=at.getHours()*3600+at.getMinutes()*60+at.getSeconds();
    const mark=document.createElement('button');mark.type='button';mark.className='timeline-event '+event.label;
    mark.style.left=(second/86400*100)+'%';mark.title=event.label+' · '+clockText(second,true);mark.setAttribute('aria-label','Vai al rilevamento '+event.label+' delle '+clockText(second,true));
    mark.addEventListener('click',click=>{click.stopPropagation();archiveStrip.mark(event)});
    events.append(mark);
  }
  for(let hour=0;hour<24;hour++){
    const button=document.createElement('button');button.type='button';button.className='hour-button';
    button.dataset.hour=String(hour);button.textContent=String(hour).padStart(2,'0')+':00';
    const available=ranges.some(s=>s.start<(hour+1)*3600&&s.end>hour*3600);
    button.disabled=!available;
    if(available){button.classList.add('available');button.setAttribute('aria-label','Riproduci dalle '+button.textContent);button.addEventListener('click',()=>seekRecording(hour*3600))}
    hours.append(button);
  }
  const total=recordingSegments.reduce((sum,s)=>sum+Math.max(0,Math.min(86400,clipClock(s)+s.dur)-clipClock(s)),0);
  const minutes=Math.round(total/60);
  $('record-count').textContent=`${Math.floor(minutes/60)} h ${String(minutes%60).padStart(2,'0')} min`;
  $('record-summary').textContent=`Il blu indica le ore disponibili. ${recordingEvents.length} eventi AI in questo giorno. Durante la visione, il video prosegue automaticamente.`;
  $('record-day-label').textContent=$('record-day').value;
}
// Navigazione locale ai filmati del giorno. Lo scorrimento è solo orizzontale.
const archiveStrip=(()=>{
  const list=$('record-events-list'),filter=$('record-event-kind'),panel=$('record-events');
  const first=$('record-event-first'),prev=$('record-event-prev'),next=$('record-event-next'),last=$('record-event-last');
  const labels={persona:'Persona',animale:'Animale',veicolo:'Veicolo'};
  let all=[],items=[],selected=-1;
  function second(event){
    const t=new Date(event.start);
    return t.getHours()*3600+t.getMinutes()*60+t.getSeconds()+t.getMilliseconds()/1000;
  }
  function focus(index,reveal=true){
    if(selected>=0)list.children[selected]?.removeAttribute('aria-current');
    selected=index;
    const n=items.length;
    $('record-events-count').textContent=index<0?String(n):(index+1)+' / '+n;
    first.disabled=prev.disabled=!n||index===0;
    last.disabled=next.disabled=!n||index===n-1;
    const b=list.children[index];
    if(!b)return;
    b.setAttribute('aria-current','true');
    // scrollIntoView sposterebbe anche la pagina e il video.
    if(reveal){
      const x=b.offsetLeft-list.scrollLeft;
      if(x<0||x+b.offsetWidth>list.clientWidth){
        list.scrollLeft=b.offsetLeft-(list.clientWidth-b.offsetWidth)/2;
      }
    }
  }
  function choose(i){
    const ev=items[i];if(!ev)return;
    focus(i);
    const at=second(ev);
    const covers=t=>recordingSegments.find(s=>clipClock(s)<=t&&t<clipClock(s)+Number(s.dur));
    const clip=covers(at);
    if(!clip){toast('Video non disponibile a quest’ora');return}
    const from=Math.max(0,at-5);
    clearTimeout(eventRetryTimer);preferredRecordingSecond=null;
    seekRecording(covers(from)?from:clipClock(clip),true);
  }
  function step(dir){
    if(!items.length)return;
    if(selected>=0){choose(selected+dir);return}
    if(recordingIndex<0||!recordingSegments[recordingIndex]){choose(dir<0?items.length-1:0);return}
    const now=clipClock(recordingSegments[recordingIndex])+$('playback').currentTime;
    if(dir>0){
      const index=items.findIndex(e=>second(e)>=now);
      choose(index<0?items.length-1:index);
    }else{
      let i=items.length-1;
      while(i>0&&second(items[i])>now)i--;
      choose(i);
    }
  }
  function render(){
    items=all.filter(e=>!filter.value||e.label===filter.value);
    panel.hidden=!all.length;
    const rows=document.createDocumentFragment();
    for(const [i,event] of items.entries()){
      const button=document.createElement('button');button.type='button';button.className='record-event-button';
      const title=document.createElement('strong'),icon=document.createElement('i');
      icon.className='event-key '+event.label;
      title.append(icon,labels[event.label]);
      const time=document.createElement('span');time.textContent=clockText(second(event),true);
      const info=document.createElement('small');
      const duration=Math.round((event.end-event.start)/1000);
      info.textContent=[duration>0?(duration>=60?Math.floor(duration/60)+' min '+duration%60+' s':duration+' s'):'',
        event.score>0?Math.round(event.score*100)+'%':''].filter(Boolean).join(' · ');
      button.append(title,time,info);
      button.setAttribute('aria-label','Riproduci '+labels[event.label]+' delle '+time.textContent+' '+info.textContent);
      button.onclick=()=>choose(i);
      rows.append(button);
    }
    list.replaceChildren(rows);
    if(!items.length&&all.length)list.textContent='Nessun evento per questo filtro.';
    focus(-1);
    list.scrollLeft=list.scrollWidth;
  }
  first.onclick=()=>choose(0);prev.onclick=()=>step(-1);
  next.onclick=()=>step(1);last.onclick=()=>choose(items.length-1);
  filter.onchange=render;
  list.addEventListener('keydown',e=>{
    if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;
    e.preventDefault();
    let i=Array.prototype.indexOf.call(list.children,e.target);
    if(e.key==='Home')i=0;
    else if(e.key==='End')i=items.length-1;
    else i+=e.key==='ArrowRight'?1:-1;
    if(items[i]){choose(i);list.children[i].focus({preventScroll:true})}
  });
  return {
    load(events){
      filter.value='';
      all=events.filter(e=>Object.hasOwn(labels,e.label)&&Number.isFinite(e.start)).sort((a,b)=>a.start-b.start||String(a.id).localeCompare(String(b.id)));
      render();
    },
    clearSelection(){if(selected!==-1)focus(-1)},
    mark(event){
      if(filter.value&&filter.value!==event.label){filter.value='';render()}
      choose(items.indexOf(event));
    }
  };
})();

function renderNoiseTimeline(){
  const layer=$('timeline-noise');layer.replaceChildren();
  const bins=new Map();
  for(const item of recordingNoise){
    const date=new Date(item.start*1000),minute=date.getHours()*60+date.getMinutes();
    const bin=Math.floor(minute/5);
    bins.set(bin,Math.max(Number(item.peak_db),bins.get(bin)??-100));
  }
  for(const [bin,peak] of bins){
    const level=Math.max(0,Math.min(1,(peak+55)/45));
    if(level<=0)continue;
    const bar=document.createElement('span');bar.className='noise-bar';
    bar.style.left=(bin/288*100)+'%';bar.style.width=(1/288*100)+'%';
    bar.style.height=(15+level*85)+'%';bar.style.opacity=String(0.35+level*0.65);
    layer.append(bar);
  }
}
async function loadNoise(){
  const cam=$('record-cam').value,day=$('record-day').value;
  if(!cam||!day||page!=='recordings')return;
  try{
    const levels=await request('api/noise/'+encodeURIComponent(cam)+'?day='+encodeURIComponent(day));
    if(cam!==$('record-cam').value||day!==$('record-day').value)return;
    recordingNoise=levels;renderNoiseTimeline();
  }catch{recordingNoise=[];renderNoiseTimeline()}
}
function playRecording(index, offset=0) {
  if(index<0||index>=recordingSegments.length)return;
  const segment=recordingSegments[index],video=$('playback');
  const url=apiUrl('api/recording/'+encodeURIComponent($('record-cam').value)+'/'+encodeURIComponent(segment.name));
  recordingIndex=index;pendingSeek=Math.max(0,offset);
  $('playback-title').textContent=$('record-day').value+' · '+clockText(clipClock(segment));
  $('player-empty').hidden=true;video.hidden=false;
  updatePlaybackPosition(clipClock(segment)+pendingSeek);
  video.dataset.recordingUrl=url;
  video.dataset.convertRetry='0';
  if(video.src===new URL(url,location.href).href&&video.readyState>=1){
    video.currentTime=Math.min(pendingSeek,Math.max(0,video.duration-.1));video.play().catch(()=>{});
  }else{video.src=url;video.load()}
  preloadNextRecording(index);
}
function seekRecording(seconds,fromEvent=false) {
  if(!fromEvent)archiveStrip.clearSelection();
  if(!recordingSegments.length){toast('Nessuna registrazione disponibile a quest’ora');return}
  const target=Math.max(0,Math.min(86399,seconds));
  let index=recordingSegments.findIndex(s=>clipClock(s)<=target&&target<clipClock(s)+s.dur);
  if(index<0)index=recordingSegments.findIndex(s=>clipClock(s)>target);
  if(index<0)index=recordingSegments.length-1;
  const start=clipClock(recordingSegments[index]);
  playRecording(index,target>=start&&target<start+recordingSegments[index].dur?target-start:0);
}
function hideRecordingPreview(){
  const preview=$('timeline-preview'),video=$('timeline-preview-video');
  preview.hidden=true;previewIndex=-1;video.pause();video.removeAttribute('src');video.load();
}
function previewRecording(seconds){
  if(!recordingSegments.length)return;
  previewSecond=Math.max(0,Math.min(86399,seconds));
  const preview=$('timeline-preview'),video=$('timeline-preview-video');
  preview.hidden=false;preview.style.left=Math.max(9,Math.min(91,previewSecond/86400*100))+'%';
  $('timeline-preview-clock').textContent=clockText(previewSecond,true);
  let index=recordingSegments.findIndex(s=>clipClock(s)<=previewSecond&&previewSecond<clipClock(s)+s.dur);
  if(index<0)index=recordingSegments.findIndex(s=>clipClock(s)>previewSecond);
  if(index<0)index=recordingSegments.length-1;
  const segment=recordingSegments[index];
  previewOffset=Math.max(0,Math.min(previewSecond-clipClock(segment),segment.dur-.1));
  if(previewIndex===index){
    if(Date.now()-previewLast>=140&&video.readyState>=1&&Math.abs(video.currentTime-previewOffset)>.3){
      previewLast=Date.now();try{video.currentTime=previewOffset}catch{}
    }
    return;
  }
  previewIndex=index;previewLast=Date.now();
  video.src=apiUrl('api/recording/'+encodeURIComponent($('record-cam').value)+'/'+encodeURIComponent(segment.name));
  video.load();
}
function timelineSecond(event){
  const rect=$('record-timeline').getBoundingClientRect();
  return Math.max(0,Math.min(86399,(event.clientX-rect.left)/rect.width*86400));
}
function exactRecordingSecond(){
  const value=$('record-time').value.trim(),match=/^(\d{2}):(\d{2})(?::(\d{2}))?$/.exec(value);
  if(!match)return null;
  const hour=Number(match[1]),minute=Number(match[2]),second=Number(match[3]||0);
  return hour<24&&minute<60&&second<60?hour*3600+minute*60+second:null;
}
function seekExactRecordingTime(){
  const second=exactRecordingSecond();
  if(second==null){toast('Inserisci un orario valido nel formato HH:MM:SS');return}
  seekRecording(second);
}
async function loadRecordings() {
  if(!state)return;
  const select=$('record-cam'),old=preferredRecordingCam||select.value;select.replaceChildren();
  for(const cam of state.cameras.filter(c=>c.has_source)){const opt=document.createElement('option');opt.value=cam.id;opt.textContent=cam.name;select.append(opt)}
  if([...select.options].some(o=>o.value===old))select.value=old;
  preferredRecordingCam=null;
  const daySelect=$('record-day');
  if(!select.value){daySelect.replaceChildren();renderRecordingProtection();showRecordingState('Configura una telecamera ONVIF per vedere le registrazioni.');return}
  const token=++recordingLoad;
  archiveStrip.load([]);
  try{
    const days=await request('api/days/'+encodeURIComponent(select.value));
    if(token!==recordingLoad)return;
    const previous=preferredRecordingDay||daySelect.value;daySelect.replaceChildren();
    for(const item of days){const opt=document.createElement('option');opt.value=item.day;opt.textContent=item.day;daySelect.append(opt)}
    if([...daySelect.options].some(o=>o.value===previous))daySelect.value=previous;
    renderRecordingProtection();
    if(preferredRecordingSecond!=null && previous && daySelect.value!==previous){
      $('record-summary').textContent='Il video dell’evento è in preparazione…';scheduleEventRecordingRetry();return;
    }
    preferredRecordingDay=null;
    await loadSegments();
  }catch(error){if(token===recordingLoad)showRecordingState('Impossibile caricare i giorni: '+error.message)}
}
async function loadSegments() {
  const cid=$('record-cam').value,day=$('record-day').value,token=++recordingLoad;
  renderRecordingProtection();
  stopRecordingPlayback();
  archiveStrip.load([]);
  recordingEvents=[];recordingNoise=[];$('timeline-events').replaceChildren();$('timeline-noise').replaceChildren();
  if(!cid||!day){showRecordingState('Nessuna registrazione disponibile. Controlla che la registrazione continua e il disco siano attivi.');return}
  try{
    const segments=await request('api/recordings/'+encodeURIComponent(cid)+'?day='+encodeURIComponent(day));
    if(token!==recordingLoad)return;
    recordingSegments=segments.filter(s=>!s.live&&Number(s.dur)>0).sort((a,b)=>clipClock(a)-clipClock(b));
    recordingEvents=[];
    request('api/ai/events?cam='+encodeURIComponent(cid)+'&day='+encodeURIComponent(day)).then(events=>{
      if(token!==recordingLoad || page!=='recordings')return;
      recordingEvents=events;archiveStrip.load(events);renderRecordingTimeline();
    }).catch(()=>{});
    if(!recordingSegments.length){showRecordingState(preferredRecordingSecond!=null?'Il video dell’evento è in preparazione…':'Nessuna registrazione completata in questo giorno.');if(preferredRecordingSecond!=null)scheduleEventRecordingRetry();return}
    renderRecordingTimeline();
    loadNoise();
    if(preferredRecordingSecond!=null){
      const second=preferredRecordingSecond;
      const match=recordingSegments.find(s=>clipClock(s)<=second+5&&clipClock(s)+s.dur>second+5);
      if(match){preferredRecordingSecond=null;clearTimeout(eventRetryTimer);seekRecording(Math.max(second,clipClock(match)))}
      else{$('record-summary').textContent='Il video dell’evento è in preparazione…';scheduleEventRecordingRetry()}
    }
  }catch(error){if(token===recordingLoad)showRecordingState('Impossibile caricare le registrazioni: '+error.message)}
}

async function loadAISettings(){
  try{
    aiState=await request('api/ai/state');
    if(page!=='settings')return;
    $('ai-enabled').checked=aiState.enabled;
    $('zones-only').checked=!!aiState.zones_only;
    const defined=Object.values(aiState.cams).filter(c=>c.zone).length;
    $('zone-info').textContent=defined+' zone configurate. Senza zona il rilevamento resta su tutta l’immagine. '+(aiState.zone_helper?'Automazioni HA: '+aiState.zone_helper:'Interruttore HA in attesa di collegamento');
    $('ai-max-cameras').value=String(aiState.max_cameras);
    $('ai-latency').value=String(aiState.latency||0);
    // le registrazioni nuove hanno l'orario giusto da sole: la correzione a mano serve solo finché restano le vecchie
    const manualLatency=aiState.latency_needed!==false;
    $('ai-latency-label').hidden=!manualLatency;$('ai-latency-help').hidden=!manualLatency;
    $('ai-status').textContent=`${aiState.status} · ${aiState.inferences} analisi · ${aiState.ms} ms in media${aiState.second_looks?` · ${aiState.second_looks} secondi sguardi`:''}`;
    const h=aiState.health;
    if(h) $('ai-status').textContent+=' · '+h.fps+' analisi/s · '+h.pending+' in coda · '+h.restarts+' riavvii AI · Monitoraggio: '+h.minutes+' min, '+h.samples+' campioni, '+h.gaps+' intervalli da verificare'+(h.last_error?' · Ultimo errore: '+h.last_error:'');
    const list=$('ai-camera-list');list.replaceChildren();
    for(const [id,cam] of Object.entries(aiState.cams)){
      const box=document.createElement('div');box.className='ai-camera';
      const heading=document.createElement('strong');heading.textContent=cam.name;box.append(heading);
      const small=document.createElement('small');
      let aiStatus=!cam.detect?'Rilevamento disattivato':cam.limited?'Fuori dal limite delle camere AI: aumenta «Telecamere analizzate insieme»':cam.error||(!cam.watching?'In attesa del video':cam.frame_age_s>5?'Video fermo da '+Math.round(cam.frame_age_s)+' s':cam.motion?'Movimento rilevato: analisi in corso':'Controllo periodico in corso');
      if(cam.watching)aiStatus+=` · ${cam.frames} fotogrammi · ${cam.inferences} analisi · ${cam.persona} persone nel fotogramma · ${cam.source||'Profilo principale'}${cam.decode?` · decodifica ${cam.decode}`:''}`;
      small.textContent=aiStatus;box.append(small);
      const options=document.createElement('div');options.className='ai-camera-options';
      for(const [field,label] of [['detect','Rileva'],['persona','Persone'],['veicolo','Veicoli'],['animale','Animali']]){
        const input=document.createElement('input');input.type='checkbox';input.checked=field==='detect'?cam.detect:cam.labels[field];
        input.addEventListener('change',()=>saveAI({cam:id,[field]:input.checked}));
        const wrapper=document.createElement('label');wrapper.append(input,' '+label);options.append(wrapper);
      }
      const select=document.createElement('select');
      for(const [value,label] of [[0,'Bassa'],[1,'Normale'],[2,'Alta']]){const option=document.createElement('option');option.value=value;option.textContent=label;select.append(option)}
      select.value=String(cam.sensitivity);select.addEventListener('change',()=>saveAI({cam:id,sensitivity:Number(select.value)}));
      const wrapper=document.createElement('label');wrapper.append('Sensibilità ',select);options.append(wrapper);
      const cadence=document.createElement('select');
      for(const [value,label] of [[1500,'Rapido · 1,5 s'],[2500,'Bilanciato · 2,5 s'],[4000,'Risparmio · 4 s']]){
        const option=document.createElement('option');option.value=value;option.textContent=label;cadence.append(option);
      }
      cadence.value=String(cam.idle_interval_ms||1500);
      cadence.addEventListener('change',()=>saveAI({cam:id,idle_interval_ms:Number(cadence.value)}));
      const cadenceLabel=document.createElement('label');cadenceLabel.append('Controllo senza movimento ',cadence);
      options.append(cadenceLabel);box.append(options);
      if ('zone' in cam) box.append(zoneControls(id,cam));
      list.append(box);
    }
  }catch(error){$('ai-status').textContent='AI non disponibile: '+error.message}
}
async function saveAI(body){
  try{await request('api/ai/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});await loadAISettings();toast('Rilevamento AI aggiornato')}
  catch(error){toast(error.message);await loadAISettings()}
}
let zoneHistory=false;
function selectHistory(zones){
  zoneHistory=zones;
  for(const [id,selected] of [['history-zone',zones],['history-all',!zones]]){
    $(id).classList.toggle('primary',selected);
    $(id).setAttribute('aria-pressed',String(selected));
  }
  $('events-label').value=zones?'persona':'';
  $('events-label').disabled=zones;
  $('events-description').textContent=zones?'Persone rilevate con Solo zone attivo. Senza zona vale tutta l’immagine.':'Con Solo zone attivo si salvano solo i rilevamenti nelle aree selezionate. Senza zona vale tutta l’immagine.';
  loadEvents();
}
$('history-zone').onclick=()=>selectHistory(true);
$('history-all').onclick=()=>selectHistory(false);
async function loadEvents(more=false){
  const requestId=++eventRequest;
  if(!more){eventCursor=0;$('events-list').replaceChildren()}
  $('events-status').textContent='Caricamento eventi…';
  const params=new URLSearchParams({cam:$('events-cam').value,label:$('events-label').value,limit:'60'});
  if(zoneHistory)params.set('scope','zones');
  const day=$('events-day').value;
  if(day)params.set('day',day);
  else if(more&&eventCursor)params.set('before',String(eventCursor));
  try{
    const events=await request('api/ai/events?'+params);
    if(page!=='events'||requestId!==eventRequest)return;
    if(day)events.sort((a,b)=>b.start-a.start);
    $('events-status').textContent=events.length?`${events.length} eventi caricati`:'Nessun evento per questi filtri';
    $('events-more').hidden=Boolean(day)||events.length<60;
    if(events.length)eventCursor=events[events.length-1].start;
    for(const ev of events){
      const card=document.createElement('article');card.className='event-card';
      const image=document.createElement('img');image.alt='';image.loading='lazy';image.src=apiUrl('api/ai/event/'+encodeURIComponent(ev.id)+'.jpg');card.append(image);
      const body=document.createElement('div');body.className='event-body';
      const heading=document.createElement('strong');heading.textContent=({persona:'Persona',veicolo:'Veicolo',animale:'Animale'})[ev.label]||ev.label;body.append(heading);
      const desc=document.createElement('small');desc.textContent=`${ev.camName} · ${new Date(ev.start).toLocaleString('it-IT')} · ${Math.round(ev.score*100)}%`;body.append(desc);
      const actions=document.createElement('div');actions.className='event-actions';
      const rec=document.createElement('button');rec.textContent='◷ Registrazione';rec.addEventListener('click',()=>openEventRecording(ev));actions.append(rec);
      const live=document.createElement('button');live.textContent='◉ Live';live.addEventListener('click',()=>{setPage('live');openCameraDetail(ev.cam)});actions.append(live);
      body.append(actions);card.append(body);$('events-list').append(card);
    }
  }catch(error){if(requestId===eventRequest)$('events-status').textContent='Impossibile caricare gli eventi: '+error.message}
}
function openEventRecording(ev){
  const at=new Date(ev.start);
  preferredRecordingCam=ev.cam;
  preferredRecordingDay=[at.getFullYear(),String(at.getMonth()+1).padStart(2,'0'),String(at.getDate()).padStart(2,'0')].join('-');
  preferredRecordingSecond=Math.max(0,at.getHours()*3600+at.getMinutes()*60+at.getSeconds()-5);
  clearTimeout(eventRetryTimer);eventRetryDeadline=Date.now()+90000;
  setPage('recordings');
}
function scheduleEventRecordingRetry(){
  clearTimeout(eventRetryTimer);
  if(Date.now()>=eventRetryDeadline){preferredRecordingSecond=null;toast('Video ancora non disponibile. Riprova tra poco.');return}
  eventRetryTimer=setTimeout(()=>{if(page==='recordings'&&preferredRecordingSecond!=null)loadRecordings()},3000);
}

document.querySelectorAll('.nav').forEach(el=>el.addEventListener('click',()=>setPage(el.dataset.page)));
$('zones-only').addEventListener('change',async event=>{
  const toggle=event.target;
  toggle.disabled=true;
  try {await saveAI({zones_only:toggle.checked})} finally {toggle.disabled=false}
});
$('ai-enabled').addEventListener('change',event=>saveAI({enabled:event.target.checked}));
$('ai-max-cameras').addEventListener('change',event=>saveAI({max_cameras:Number(event.target.value)}));
$('ai-latency').addEventListener('change',event=>saveAI({latency:Math.max(0,Math.min(30,Number(event.target.value)||0))}));
$('events-cam').addEventListener('change',()=>loadEvents());
$('events-label').addEventListener('change',()=>loadEvents());
$('events-day').addEventListener('change',()=>loadEvents());
$('events-refresh').addEventListener('click',()=>loadEvents());
$('events-more').addEventListener('click',()=>loadEvents(true));
$('detail-close').addEventListener('click',()=>closeCameraDetail());
$('detail-prev').addEventListener('click',()=>changeDetailCamera(-1));
$('detail-next').addEventListener('click',()=>changeDetailCamera(1));
$('detail-reload').addEventListener('click',()=>{if(detailCamId)loadDetailCamera(detailCamId)});
$('detail-ptz-toggle').addEventListener('click',()=>{const p=$('detail-ptz');p.hidden=!p.hidden;$('detail-ptz-toggle').setAttribute('aria-pressed',String(!p.hidden))});
$('detail-light').addEventListener('click',toggleDetailLight);
$('detail-siren').addEventListener('click',detailSiren);
let sirensCommand=0;
for(const id of ['all-sirens','detail-all-sirens'])$(id).addEventListener('click',()=>{
  $('sirens-result').textContent='';
  $('sirens-dialog').showModal();
});
async function groupSirens(start){
  if(start&&!confirm('Attivare tutte le sirene per 1 minuto?'))return;
  const seq=++sirensCommand;
  $('sirens-on').disabled=true;
  $('sirens-result').textContent='Invio in corso…';
  try{
    const result=await request('api/cam/sirens?on='+(start?'1':'0'),{method:'POST',headers:{'X-EAC-Control':'sirens'}});
    if(seq===sirensCommand)$('sirens-result').textContent=start?'Avvio inviato · 1 minuto':result.stopped?'Ciclo fermato · Sirene spente in Home Assistant':'Arresto inviato · Conferma in attesa. Controlla in Home Assistant.';
  }catch(e){if(seq===sirensCommand)$('sirens-result').textContent='Comando non confermato. '+e.message}
  finally{if(seq===sirensCommand)$('sirens-on').disabled=false}
}
$('sirens-on').addEventListener('click',()=>groupSirens(true));
$('sirens-off').addEventListener('click',()=>groupSirens(false));
$('detail-settings').addEventListener('click',()=>{if(detailCamId)openCamSettings(detailCamId)});
$('camset-close').addEventListener('click',()=>$('camset-dialog').close());
for(const b of document.querySelectorAll('#detail-ptz button')){
  const dir=b.dataset.dir;
  const start=e=>{e.preventDefault();if(ptzActive)return;if(e.pointerId!=null)try{b.setPointerCapture(e.pointerId)}catch{}ptzActive=dir;b.classList.add('pressed');ptzMove(dir,'start')};
  const stop=()=>{if(ptzActive!==dir)return;ptzActive='';b.classList.remove('pressed');ptzMove(dir,'stop')};
  b.addEventListener('pointerdown',start);b.addEventListener('pointerup',stop);b.addEventListener('lostpointercapture',stop);b.addEventListener('pointercancel',stop);b.addEventListener('contextmenu',e=>e.preventDefault());
  b.addEventListener('keydown',e=>{if((e.key==='Enter'||e.key===' ')&&!e.repeat)start(e)});b.addEventListener('keyup',e=>{if(e.key==='Enter'||e.key===' ')stop()});
}
$('detail-audio').addEventListener('click',()=>{
  if(!detailCamId||!detailAudioAvailable)return;
  detailAudioOn=!detailAudioOn;
  const video=$('detail-video');video.muted=!detailAudioOn;
  updateDetailAudioButton();
  const id=detailCamId;
  if(detailAudioOn)video.play().catch(()=>{if(detailCamId===id)detailStatus('Tocca il video per attivare l’audio')});
});
$('detail-zoom-out').addEventListener('click',()=>setDetailZoom(detailZoom-.5));
$('detail-zoom-in').addEventListener('click',()=>setDetailZoom(detailZoom+.5));
$('detail-zoom-reset').addEventListener('click',resetDetailView);
$('detail-recordings').addEventListener('click',()=>{if(!detailCamId)return;preferredRecordingCam=detailCamId;closeCameraDetail(false);setPage('recordings')});
$('detail-fullscreen').addEventListener('click',async()=>{
  try{if(document.fullscreenElement)await document.exitFullscreen();else await $('camera-detail').requestFullscreen()}
  catch{toast('Schermo intero non disponibile in questo browser')}
});
document.addEventListener('fullscreenchange',()=>{$('detail-fullscreen').textContent=document.fullscreenElement?'⛶ Esci da schermo intero':'⛶ Schermo intero'});
$('detail-video').addEventListener('playing',()=>{if(detailCamId && $('detail-video').readyState>=2){stopPreview();$('detail-video').style.opacity='1';detailStatus('')}});
$('detail-stage').addEventListener('click',()=>{if(detailCamId)$('detail-video').play().catch(()=>detailStatus('Riproduzione non disponibile'))});
$('detail-stage').style.touchAction='none';
$('detail-stage').addEventListener('pointerdown',event=>{
  if(!detailCamId)return;
  event.preventDefault();
  detailPointers.set(event.pointerId,{x:event.clientX,y:event.clientY});
  $('detail-stage').setPointerCapture?.(event.pointerId);
  if(detailPointers.size===1)detailPanStart={x:event.clientX,y:event.clientY,panX:detailPanX,panY:detailPanY};
  if(detailPointers.size===2){detailPinchDistance=detailDistance();detailPinchZoom=detailZoom;detailPanStart=null}
});
$('detail-stage').addEventListener('pointermove',event=>{
  if(!detailPointers.has(event.pointerId))return;
  event.preventDefault();
  detailPointers.set(event.pointerId,{x:event.clientX,y:event.clientY});
  if(detailPointers.size>=2){
    const distance=detailDistance();
    if(detailPinchDistance>0)setDetailZoom(detailPinchZoom*distance/detailPinchDistance);
    return;
  }
  if(detailZoom>1&&detailPanStart){
    detailPanX=detailPanStart.panX+event.clientX-detailPanStart.x;
    detailPanY=detailPanStart.panY+event.clientY-detailPanStart.y;
    clampDetailPan();applyDetailTransform();
  }
});
['pointerup','pointercancel','pointerleave'].forEach(type=>$('detail-stage').addEventListener(type,event=>{
  if(!detailPointers.has(event.pointerId))return;
  detailPointers.delete(event.pointerId);
  if(detailPointers.size===1){const point=[...detailPointers.values()][0];detailPanStart={x:point.x,y:point.y,panX:detailPanX,panY:detailPanY}}
  else if(detailPointers.size===0){detailPinchDistance=0;detailPanStart=null}
}));
$('detail-stage').addEventListener('wheel',event=>{
  if(!detailCamId)return;
  event.preventDefault();
  setDetailZoom(detailZoom+(event.deltaY<0?.25:-.25));
},{passive:false});
$('detail-stage').addEventListener('dblclick',event=>{event.preventDefault();setDetailZoom(detailZoom>1?1:2)});
document.addEventListener('keydown',event=>{
  if ($('alerts-panel')?.open) return;
  if(!detailCamId)return;
  if(event.key==='Escape'&&!document.fullscreenElement){event.preventDefault();closeCameraDetail()}
  if(event.key==='ArrowLeft'){event.preventDefault();changeDetailCamera(-1)}
  if(event.key==='ArrowRight'){event.preventDefault();changeDetailCamera(1)}
});
function toggleMenu(force) {
  const open=force===undefined?!document.body.classList.contains('menu-open'):force;
  document.body.classList.toggle('menu-open',open);$('nav-backdrop').hidden=!open;
  $('menu-button').setAttribute('aria-expanded',String(open));showControls();
}
$('menu-button').addEventListener('click',()=>toggleMenu());
$('nav-backdrop').addEventListener('click',()=>toggleMenu(false));
$('edge-hotspot').addEventListener('mouseenter',()=>{if(page==='live')document.body.classList.add('nav-hover')});
$('sidebar').addEventListener('mouseleave',()=>document.body.classList.remove('nav-hover'));
$('setup-button').addEventListener('click',()=>setPage('settings'));
function setBudget(value){budget=Number(value);if(![4,8,16].includes(budget))budget=4;localStorage.setItem('eac-live-budget',String(budget));$('live-budget').value=String(budget);$('settings-live-budget').value=String(budget);renderLive(true)}
$('live-budget').addEventListener('change',()=>setBudget($('live-budget').value));
$('reorder-button').addEventListener('click',()=>setReorderMode(!reorderMode));
$('settings-live-budget').addEventListener('change',()=>setBudget($('settings-live-budget').value));
$('refresh-button').addEventListener('click',async()=>{try{state=await request('api/refresh',{method:'POST'});renderSettings();renderLive(true);toast('Telecamere aggiornate')}catch(error){toast(error.message)}});
$('discover-button').addEventListener('click',()=>$('refresh-button').click());
$('camera-form').addEventListener('submit',saveCamera);
$('dialog-close').addEventListener('click',()=>$('camera-dialog').close());
$('storage-form').addEventListener('submit',saveStorage);
for(const id of ['storage-path','retention-days','max-gb'])$(id).addEventListener('input',()=>{storageDirty=true});
$('copy-key').addEventListener('click',async()=>{try{await navigator.clipboard.writeText(state.client_key);toast('Codice copiato')}catch{toast('Seleziona e copia il codice mostrato')}});
$('key-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const key=$('new-client-key').value.trim();
  try{await request('api/client-key',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key})});$('new-client-key').value='';toast('Codice aggiornato: riconnetti le app già collegate');await update()}
  catch(error){toast(error.message)}
});
$('generate-client-key').addEventListener('click',()=>{
  const bytes=new Uint8Array(12);crypto.getRandomValues(bytes);
  $('new-client-key').value=Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('').slice(0,16);
  $('new-client-key').focus();
});
$('show-camera-names').addEventListener('change',async event=>{
  try{await request('api/view',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({show_names:event.target.checked})});await update();toast('Vista aggiornata')}
  catch(error){event.target.checked=!event.target.checked;toast(error.message)}
});
$('record-cam').addEventListener('change',loadRecordings);$('record-day').addEventListener('change',loadSegments);$('record-refresh').addEventListener('click',loadRecordings);
$('record-go-time').addEventListener('click',seekExactRecordingTime);$('record-time').addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();seekExactRecordingTime()}});
$('record-protect').addEventListener('click',()=>{const cid=$('record-cam').value,day=$('record-day').value;if(cid&&day)saveRecordingProtection(cid,day,!((state?.protected_recordings?.[cid]||[]).includes(day)))});
for(const [id,step] of [['record-prev',1],['record-next',-1]])$(id).addEventListener('click',()=>{
  const select=$('record-day'),next=select.selectedIndex+step;
  if(next>=0&&next<select.options.length){select.selectedIndex=next;loadSegments()}
});
$('timeline-preview-video').addEventListener('loadedmetadata',()=>{try{$('timeline-preview-video').currentTime=previewOffset}catch{}});
$('record-timeline').addEventListener('pointerdown',event=>{
  if(event.button!==0||event.target.closest('.timeline-event'))return;
  previewDragging=true;previewRecording(timelineSecond(event));
  event.currentTarget.setPointerCapture(event.pointerId);event.preventDefault();
});
$('record-timeline').addEventListener('pointermove',event=>{
  if(!previewDragging&&event.target.closest('.timeline-event')){hideRecordingPreview();return}
  if(previewDragging||event.pointerType==='mouse')previewRecording(timelineSecond(event));
});
$('record-timeline').addEventListener('pointerup',event=>{
  if(!previewDragging)return;
  previewDragging=false;previewRecording(timelineSecond(event));
  const target=previewSecond;hideRecordingPreview();seekRecording(target);skipTimelineClick=true;
});
$('record-timeline').addEventListener('pointercancel',()=>{previewDragging=false;hideRecordingPreview()});
$('record-timeline').addEventListener('pointerleave',()=>{if(!previewDragging)hideRecordingPreview()});
$('record-timeline').addEventListener('click',event=>{
  if(skipTimelineClick){skipTimelineClick=false;return}
  seekRecording(timelineSecond(event));
});
$('record-timeline').addEventListener('keydown',event=>{
  const current=recordingIndex<0?0:clipClock(recordingSegments[recordingIndex])+$('playback').currentTime;
  const delta=event.key==='ArrowRight'?60:event.key==='ArrowLeft'?-60:event.key==='PageUp'?3600:event.key==='PageDown'?-3600:0;
  if(delta){event.preventDefault();seekRecording(current+delta)}
  else if(event.key==='Home'){event.preventDefault();seekRecording(0)}
  else if(event.key==='End'){event.preventDefault();seekRecording(86399)}
});
$('playback').addEventListener('loadedmetadata',()=>{
  const video=$('playback');
  if(recordingIndex<0)return;
  if(Number.isFinite(video.duration))video.currentTime=Math.min(pendingSeek,Math.max(0,video.duration-.1));
  video.playbackRate=Number($('record-speed').value);
  video.play().catch(()=>{});
});
$('record-audio').addEventListener('click',()=>{
  const video=$('playback');video.muted=!video.muted;
  $('record-audio').textContent=video.muted?'🔇 Muto':'🔊 Audio';
  $('record-audio').setAttribute('aria-pressed',String(!video.muted));
});
$('record-speed').addEventListener('change',()=>{$('playback').playbackRate=Number($('record-speed').value)});
let recordingZoom=1;
function setRecordingZoom(value){recordingZoom=Math.max(1,Math.min(4,value));$('playback').style.transform='scale('+recordingZoom+')'}
$('record-zoom-in').addEventListener('click',()=>setRecordingZoom(recordingZoom+.5));
$('record-zoom-out').addEventListener('click',()=>setRecordingZoom(recordingZoom-.5));
$('record-zoom-reset').addEventListener('click',()=>setRecordingZoom(1));
$('playback').addEventListener('timeupdate',()=>{
  if(recordingIndex>=0)updatePlaybackPosition(clipClock(recordingSegments[recordingIndex])+$('playback').currentTime);
});
// Fermo immagine tra uno spezzone e l'altro: l'ultimo fotogramma resta disegnato finché il nuovo file
// non mostra l'immagine (prima ogni 30 s compariva un lampo nero, a qualunque velocità).
let holdTimer=0;
function holdPlaybackFrame(){
  const video=$('playback');if(video.readyState<2||!video.videoWidth)return;
  let c=$('playback-hold');
  if(!c){c=document.createElement('canvas');c.id='playback-hold';c.style.cssText='position:absolute;inset:0;width:100%;height:100%;object-fit:contain;pointer-events:none;z-index:1';video.insertAdjacentElement('afterend',c);if(getComputedStyle(video.parentElement).position==='static')video.parentElement.style.position='relative'}
  try{c.width=video.videoWidth;c.height=video.videoHeight;c.getContext('2d').drawImage(video,0,0,c.width,c.height);c.style.transform=video.style.transform||'';c.hidden=false;releasePlaybackHold(5000)}catch{c.hidden=true}
}
function releasePlaybackHold(delay=0){clearTimeout(holdTimer);holdTimer=setTimeout(()=>{const c=$('playback-hold');if(c)c.hidden=true},delay)}
$('playback').addEventListener('playing',()=>releasePlaybackHold(150));
$('playback').addEventListener('ended',()=>{
  if(recordingIndex+1<recordingSegments.length){holdPlaybackFrame();playRecording(recordingIndex+1)}
  else toast('Fine delle registrazioni disponibili');
});
$('playback').addEventListener('error',()=>{
  if(recordingIndex<0)return;
  // Se il file della telecamera è HEVC/H.265, chiedi una copia H.264 al
  // registratore: è lo stesso comportamento usato dalle app TV/telefono.
  if($('playback').dataset.convertRetry!=='1'&&$('playback').dataset.recordingUrl){
    $('playback').dataset.convertRetry='1';
    $('playback').src=$('playback').dataset.recordingUrl+'?conv=1';
    $('playback').load();
    return;
  }
  $('player-empty').hidden=false;$('player-empty').querySelector('strong').textContent='Video non riproducibile';
  $('player-empty').querySelector('small').textContent='Aggiorna le registrazioni o scegli un altro orario.';
  $('playback').hidden=true;
});
document.querySelectorAll('[data-jump]').forEach(el=>el.addEventListener('click',()=>$((el.dataset.jump)).scrollIntoView({behavior:'smooth',block:'start'})));
document.addEventListener('mousemove',showControls);document.addEventListener('touchstart',event=>{if(event.touches[0]&&event.touches[0].clientY<85)showControls()},{passive:true});
window.addEventListener('resize',()=>{clampDetailPan();applyDetailTransform();if(page==='live')renderLive(true)});
setPage(['live','recordings','events','settings'].includes(new URLSearchParams(location.search).get('page'))?new URLSearchParams(location.search).get('page'):'live');update();setInterval(update,10000);setInterval(()=>{if(page==='live')for(const image of document.querySelectorAll('.tile-snapshot'))image.src=image.src.replace(/([?&])t=\d+/, '$1t='+Date.now())},30000);
setInterval(loadNoise,30000);

// finestra o scheda abbandonata con un tasto PTZ premuto: si ferma subito
window.addEventListener('blur',()=>{if(!ptzActive)return;const d=ptzActive;ptzActive='';for(const b of document.querySelectorAll('#detail-ptz button.pressed'))b.classList.remove('pressed');ptzMove(d,'stop')});


function zoneControls(id,cam) {
  const row=document.createElement('div');
  row.className='zone-controls';
  const edit=document.createElement('button');
  edit.textContent=cam.zone?'Modifica zona':'Disegna zona';
  edit.onclick=()=>editZone(id,cam);
  row.append(edit);
  if(cam.zone){
    const remove=document.createElement('button');
    remove.textContent='Rimuovi zona';
    remove.onclick=()=>{if(confirm('Rimuovere la zona e rilevare sull’intera immagine?'))saveAI({cam:id,zone:null})};
    row.append(remove);
  }
  return row;
}

function editZone(id,cam){
  const dialog=document.createElement('dialog');
  dialog.className='zone-editor';
  dialog.setAttribute('aria-label','Zona di rilevamento');
  dialog.innerHTML=`
    <div class="eyebrow">ZONA DI RILEVAMENTO AI</div>
    <h2></h2>
    <p>Tocca almeno tre punti del contorno, poi chiudi la forma. Trascina un punto per correggerlo o l’interno per spostare tutta la zona. Includi il pavimento dove poggiano piedi o ruote.</p>
    <div class="zone-frame"><img alt="Anteprima della telecamera" draggable="false"><svg viewBox="0 0 1 1" preserveAspectRatio="none" aria-hidden="true"><path fill-rule="evenodd"/><polyline vector-effect="non-scaling-stroke"/></svg><div class="handles"></div></div>
    <p role="status">Caricamento anteprima…</p>
    <div class="zone-actions zone-tools">
      <button class="finish">Chiudi forma</button><button class="undo">Indietro</button><button class="clear">Ridisegna</button>
    </div>
    <div class="zone-actions">
      <button class="reload">Aggiorna immagine</button>
      <button class="cancel">Annulla</button>
      <button class="primary" disabled>Salva zona</button>
    </div>`;
  const find=selector=>dialog.querySelector(selector);
  find('h2').textContent=cam.name;
  const frame=find('.zone-frame'), handles=find('.handles'), status=find('[role=status]');
  const save=find('.primary'), cancel=find('.cancel'), finish=find('.finish');
  let zone=cam.zone_points||[], closed=zone.length>=3, start=null, ready=false, busy=false;
  const history=[];
  function snapshot(){return {zone:zone.map(p=>p.slice()),closed}}
  function restore(old){zone=old.zone;closed=old.closed;paint()}
  function remember(old){history.push(old);if(history.length>60)history.shift()}
  function paint(){
    const coords=zone.map(p=>p.join(','));
    find('polyline').setAttribute('points',(closed?coords.concat(coords[0]):coords).join(' '));
    find('path').setAttribute('d',closed?'M0 0H1V1H0Z M'+coords.join(' L')+' Z':'');
    handles.replaceChildren(...zone.map(([x,y],i)=>{
      const dot=document.createElement('i');
      dot.style.left=(100*x)+'%';dot.style.top=(100*y)+'%';
      if(!closed && i===0)dot.className='first';
      return dot;
    }));
    finish.hidden=closed;
    finish.disabled=busy||!ready||zone.length<3||!!start;
    find('.undo').disabled=busy||!history.length||!!start;
    find('.clear').disabled=busy||!zone.length||!!start;
    find('.reload').disabled=busy||!!start;
    save.disabled=busy||!ready||zone.length<3||!!start;
    if(ready)status.textContent=closed?'Trascina un lato per aggiungere un punto. Ricontrolla la zona dopo aver mosso la telecamera.':zone.length+' / 32 punti · Tocca il primo punto per chiudere.';
  }
  finish.onclick=()=>{remember(snapshot());closed=true;paint()};
  find('.clear').onclick=()=>{remember(snapshot());zone=[];closed=false;paint()};
  find('.undo').onclick=()=>{if(history.length)restore(history.pop())};
  function refresh(){
    ready=false;save.disabled=true;frame.hidden=true;
    status.textContent='Caricamento anteprima…';
    const img=new Image();
    img.alt='Anteprima della telecamera';img.draggable=false;
    find('img').replaceWith(img);
    img.onload=()=>{
      if(img!==find('img'))return;
      frame.hidden=false;ready=true;paint();
    };
    img.onerror=()=>{if(img===find('img'))status.textContent='Anteprima non disponibile. Riprova con Aggiorna immagine.'};
    img.src=apiUrl('api/snapshot/'+encodeURIComponent(id)+'?t='+Date.now());
  }
  function point(e){
    const bounds=frame.getBoundingClientRect();
    const clamp=n=>Math.min(1,Math.max(0,n));
    return [clamp((e.clientX-bounds.left)/bounds.width),clamp((e.clientY-bounds.top)/bounds.height)];
  }
  function hit([x,y]){
    const {width:w,height:h}=frame.getBoundingClientRect();
    let inside=false, closest=17, index=-1, edge=-1, distance=11;
    zone.forEach(([a,b],i)=>{
      const d=Math.hypot((x-a)*w,(y-b)*h);
      if(d<closest){index=i;closest=d}
      if(!closed)return;
      const [c,d2]=zone[(i+1)%zone.length];
      if((b>y)!==(d2>y) && x<(c-a)*(y-b)/(d2-b)+a)inside=!inside;
      const u=(c-a)*w,v=(d2-b)*h;
      const t=Math.max(0,Math.min(1,((x-a)*w*u+(y-b)*h*v)/(u*u+v*v||1)));
      const dist=Math.hypot((x-a)*w-t*u,(y-b)*h-t*v);
      if(dist<distance){edge=i;distance=dist}
    });
    return {index,edge,inside};
  }
  frame.onpointerdown=e=>{
    if(!ready||busy||start||e.button!==0)return;
    const pos=point(e), old=snapshot();
    let {index,edge,inside}=hit(pos);
    const closeTap=index===0&&!closed&&zone.length>=3;
    if(index<0){
      if(!closed || (edge>=0 && zone.length<32)){
        if(zone.length>=32){status.textContent='Limite di 32 punti. Chiudi la forma.';return}
        index=closed?edge+1:zone.length;
        zone.splice(index,0,pos);
      }else if(!inside){status.textContent='Trascina dall’interno oppure scegli Ridisegna.';return}
    }
    start={id:e.pointerId,pos,old,index,closeTap,sx:e.clientX,sy:e.clientY};
    frame.setPointerCapture(e.pointerId);paint();
  };
  function drag(e){
    if(start?.id!==e.pointerId)return;
    const [x,y]=point(e);
    const {old,index,pos}=start;
    if(index>=0){
      if(!start.closeTap||Math.hypot(e.clientX-start.sx,e.clientY-start.sy)>5){
        start.closeTap=false;zone[index]=[x,y];
      }
    }else{
      const shift=[x,y].map((v,k)=>{
        const values=old.zone.map(p=>p[k]);
        return Math.max(-Math.min(...values),Math.min(1-Math.max(...values),v-pos[k]));
      });
      zone=old.zone.map(([a,b])=>[a+shift[0],b+shift[1]]);
    }
    paint();
  }
  frame.onpointermove=drag;
  frame.onpointerup=e=>{
    if(start?.id!==e.pointerId)return;
    drag(e);
    if(start.closeTap)closed=true;
    remember(start.old);start=null;paint();
  };
  frame.onlostpointercapture=()=>{if(start){const old=start.old;start=null;restore(old)}};
  find('.reload').onclick=refresh;
  cancel.onclick=()=>dialog.close();
  dialog.oncancel=e=>{if(busy)e.preventDefault()};
  dialog.onclose=()=>dialog.remove();
  save.onclick=async()=>{
    if(!ready||zone.length<3||busy||start)return;
    busy=true;cancel.disabled=true;paint();
    try{
      const data=await request('api/ai/config',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({cam:id,zone})});
      if(!data.cams[id].zone)throw Error('Zona non salvata');
      dialog.close();toast('Zona salvata');
      await loadAISettings();
    }catch(error){
      busy=false;cancel.disabled=false;paint();status.textContent=error.message;
    }
  };
  document.body.append(dialog);dialog.showModal();refresh();
}
