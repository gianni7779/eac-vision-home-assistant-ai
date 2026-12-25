'use strict';
(() => {
  const dialog = $('mp3-dialog'), fileInput = $('mp3-file'), pick = $('mp3-pick');
  const play = $('mp3-play'), stop = $('mp3-stop'), status = $('mp3-status');
  const progress = $('mp3-progress'), list = $('mp3-list'), open = $('mp3-open');
  const block = 768*1024;
  const cloud = $('mp3-cloud');
  const save = $('mp3-save'), saved = $('mp3-saved'), note = $('mp3-note');
  let writing = false, lastTracks = '';
  cloud.checked = false;
  let file, job = {}, transfer, timer, generation = 0, selection = '', checked = false;
  function post(path, id, body, type) {
    const headers = {'X-EAC-Control':'mp3'};
    if (id) headers['X-EAC-Job'] = id;
    if (type) headers['Content-Type'] = type;
    return request('api/mp3/'+path, {method:'POST', headers, body});
  }
  function buttons(){
    const busy = Boolean(transfer || job.active || writing);
    open.dataset.busy = String(busy);
    play.disabled = busy || !checked || !file;
    save.disabled = play.disabled;
    for (const button of saved.querySelectorAll('button')) button.disabled = busy || !checked;
    stop.disabled = !(transfer || job.active) || job.phase === 'stopping' || Boolean(transfer?.cancelled);
    pick.disabled = busy;
    cloud.disabled = busy || !file;
  }
  function clock(t) {
    return Math.floor(t/60)+':'+String(Math.floor(t%60)).padStart(2,'0');
  }
  function render(next){
    job = next;
    checked = true;
    buttons();
    progress.hidden = !job.active;
    if (job.phase === 'upload') progress.value = job.received/job.size;
    else if (job.phase === 'playing') progress.value = job.elapsed/job.duration;
    else progress.removeAttribute('value');
    if (job.active || (job.id && job.id !== selection)){
      const timing = job.phase === 'playing' ? ' · '+clock(job.elapsed)+' / '+clock(job.duration) : '';
      const spread = job.spread_ms != null ? ' · Scarto all’invio '+job.spread_ms.toLocaleString('it-IT')+' ms' : '';
      status.textContent = job.message+timing+spread;
      list.replaceChildren(...job.cameras.map(row=>{
        const li = document.createElement('li'), name = document.createElement('span'), info = document.createElement('strong');
        name.textContent = name.title = row.name;
        info.textContent = (row.route ? row.route+' · ' : '')+row.state+(row.volume == null ? '' : ' · '+row.volume+'%');
        if (row.detail) info.title = row.detail;
        if (/non |interrotto|occupato|rifiutato|senza |salti|Fuori tempo/.test(row.state)) info.dataset.kind = 'warn';
        else if (/^Invio (in corso|completato)|^Pronta/.test(row.state)) info.dataset.kind = 'ok';
        li.append(name, info);
        return li;
      }));
    }
    if ((job.active || dialog.open) && !transfer) schedule();
  }
  function schedule(){
    clearTimeout(timer);
    timer = setTimeout(sync, job.active ? 1000 : 5000);
  }
  async function sync(){
    if (transfer || writing) return;
    const now = ++generation;
    try {
      const data = await request('api/mp3/library');
      if (now === generation) catalog(data);
    } catch {
      if (now !== generation) return;
      checked = false;
      status.textContent = 'Stato non disponibile. Riprovo…';
      buttons();
      if (dialog.open || job.active) schedule();
    }
  }
  function catalog(data) {
    const next = JSON.stringify(data.tracks);
    if (next !== lastTracks) {
      lastTracks = next;
      saved.replaceChildren(...data.tracks.map(track=>{
        const row = document.createElement('section'), label = document.createElement('span');
        label.textContent = track.name+' · '+clock(track.duration);
        const start = document.createElement('button'), remove = document.createElement('button');
        start.textContent = '▶ Riproduci';
        start.onclick = ()=>change('start',track);
        remove.textContent = 'Elimina';
        remove.onclick = ()=>{
          if (confirm('Eliminare '+track.name+' dalla libreria di tutti i dispositivi?')) change('remove',track);
        };
        row.append(label,start,remove);
        return row;
      }));
      if (!data.tracks.length) saved.textContent = 'Nessun brano salvato.';
    }
    render(data.player);
  }
  async function change(action,track) {
    if (writing || transfer || job.active) return;
    writing = true;
    ++generation;
    clearTimeout(timer);
    cloud.checked = false;
    buttons();
    note.textContent = action === 'upload' ? 'Salvataggio sul server…' : '';
    try {
      const headers = {'X-EAC-Control':'mp3'};
      if (!track) {
        headers['Content-Type'] = 'audio/mpeg';
        headers['X-EAC-Name'] = btoa(String.fromCharCode(...new TextEncoder().encode(file.name)));
      }
      const data = await request('api/mp3/'+action+(track ? '?track='+encodeURIComponent(track.id) : ''),
        {method:'POST',headers,body:track ? undefined : file});
      note.textContent = data.note;
      catalog(data);
    } catch (e) { note.textContent = e.message; }
    finally { writing = false; buttons(); schedule(); }
  }
  save.addEventListener('click',()=>change('upload'));
  open.addEventListener('click',()=>{
    dialog.showModal();
    sync();
  });
  $('mp3-close').addEventListener('click',()=>dialog.close());
  dialog.addEventListener('close',()=>{cloud.checked=false;});
  pick.addEventListener('click',()=>fileInput.click());
  fileInput.addEventListener('change',()=>{
    const choice = fileInput.files[0];
    fileInput.value = '';
    if (!choice || transfer || job.active) return;
    selection = job.id;
    note.textContent = '';
    cloud.checked = false;
    list.replaceChildren();
    file = choice.size > 0 && choice.size <= 25*1024*1024 && /\.mp3$/i.test(choice.name) ? choice : null;
    $('mp3-name').textContent = file?.name || 'Scegli un file MP3';
    $('mp3-meta').textContent = file ? (file.size/1048576).toFixed(2)+' MB · Cambia file' : 'Fino a 25 MB e 15 minuti';
    status.textContent = file ? 'Pronto per l’invio a tutte le telecamere.' : 'Scegli un file .mp3 valido fino a 25 MB.';
    buttons();
  });
  play.addEventListener('click',async ()=>{
    if (play.disabled || transfer || !file || job.active) return;
    const op = transfer = {cancelled:false, cloud:cloud.checked};
    cloud.checked = false;
    ++generation;
    clearTimeout(timer);
    buttons();
    list.replaceChildren();
    status.textContent = 'Connessione al server…';
    try {
      const first = await post('begin', null, JSON.stringify({size:file.size,cloud:op.cloud}), 'application/json');
      op.id = first.id;
      if (op.cancelled) { render(await post('stop',op.id)); return; }
      render(first);
      for (let offset=0; offset<file.size; offset+=block) {
        const next = await post('data?offset='+offset, op.id, file.slice(offset,offset+block), 'audio/mpeg');
        if (op.cancelled) return;
        render(next);
      }
      const playing = await post('play', op.id);
      if (!op.cancelled) render(playing);
    } catch (e) {
      if (op.id) await post('stop',op.id).catch(()=>{});
      if (!op.cancelled) status.textContent = e.message || 'Invio non riuscito.';
    } finally {
      transfer = null;
      buttons();
      sync();
    }
  });
  stop.addEventListener('click',async ()=>{
    ++generation;
    clearTimeout(timer);
    if (transfer) transfer.cancelled = true;
    const id = transfer ? transfer.id : job.id;
    stop.disabled = true;
    status.textContent = 'Arresto in corso…';
    if (!id) return;
    try { render(await post('stop',id)); }
    catch { status.textContent = 'Arresto non confermato. Controllo il server…'; }
    finally { buttons(); sync(); }
  });
})();
