"""Centrale. Reuse the detector, the recorders and the existing alert pipeline."""
import asyncio
import hashlib
import json
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
import shutil
from aiohttp import web
import core

PROFILES = ('off','perimeter','night','total','custom')
RIGHTS = ('live','recordings','events','arm','ptz')
ROUTES = {'cameras':'', 'views':'', 'centro':'', 'centre/status':'', 'update/list':'',
          'update/android':'','update/iphone':'','centre/mode':'arm','centre/search':'events',
          'days':'recordings','segments':'recordings','file':'recordings','recent':'recordings',
          'noise':'recordings','events':'events','event.jpg':'events','state':'events',
          'snapshot':'live','preview.jpg':'live','mjpeg':'live','live':'live','hls.m3u8':'live',
          'ptz':'ptz'}

def member(ai,key):
    if ai and key.startswith('ev1_') and len(key)==52:
        return ai.config.get('members',{}).get(hashlib.sha256(key.encode()).hexdigest())

def permits(user, path, method):
    suffix=path.removeprefix('/eacnvr/')
    if suffix.startswith('hls/'):
        suffix='hls.m3u8'
    right=ROUTES.get(suffix)
    return (right is not None and (not right or right in user['rights'])
            and method in (('POST',) if suffix=='centre/mode' else ('GET','HEAD')))

def mode(ai):
    return ai.config.get('profile','night') if ai.config['zones_only'] else 'off'

def allowed(ai,cid,clock=None):
    m=mode(ai)
    if m in ('night','off','total'):
        return True
    opts=ai.config.get('areas',{}).get(cid,{})
    if m=='perimeter':
        return opts.get('perimeter',False)
    t=clock or datetime.now().strftime('%H:%M')
    a,b=opts.get('start','00:00'),opts.get('end','00:00')
    return opts.get('custom',False) and (a<=t<b if a<b else t>=a or t<b)

def zone(ai,cfg):
    return cfg.get('zone') if mode(ai) in ('night','perimeter','custom') else None

def configure(ai, op, body, admin):
    if not isinstance(body,dict):
        raise ValueError()
    cfg=ai.config
    out={'ok':True}
    if op=='mode':
        m=body['mode']
        if m not in PROFILES:
            raise ValueError()
        if m in ('custom','perimeter') and not any(cfg.get('areas',{}).get(c,{}).get(m) for c,_ in ai.vision.configured()):
            raise ValueError()
        ai.set_zones(m!='off',profile=m)
        return out
    if not admin:
        raise web.HTTPForbidden()
    if op=='save':
        cid=body['id']
        if cid not in ai.vision.config['cameras']:
            raise ValueError()
        opts={'area':str(body['area']).strip()[:40] or 'Generale'}
        for name in ('perimeter','custom'):
            opts[name]=body.get(name) is True
        for name in ('start','end'):
            val=body[name]
            if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',val):
                raise ValueError()
            opts[name]=val
        if mode(ai)!='off':
            raise ValueError()
        field='areas'
        changes={**cfg.get(field,{}),cid:opts}
    elif op=='feedback':
        field='feedback'
        eid=body['id']
        if not re.fullmatch(r'[-_a-zA-Z0-9.]{3,110}',eid):
            raise ValueError()
        changes=dict(list(cfg.get(field,{}).items())[-4999:])
        if body.get('false') is True:
            changes[eid]=True
        else:
            changes.pop(eid,None)
    elif op in ('create','remove'):
        field='members'
        changes=cfg.get(field,{}).copy()
        if op=='remove':
            changes={k:v for k,v in changes.items() if v['id']!=body['id']}
        else:
            name=str(body['name']).strip()[:40]
            rights=[x for x in RIGHTS if x in body['rights']]
            if not name or not rights or len(changes)>=100:
                raise ValueError()
            key='ev1_'+secrets.token_hex(24)
            changes[hashlib.sha256(key.encode()).hexdigest()]={'name':name,'id':secrets.token_hex(8),'rights':rights}
            out['code']=key
    else:
        raise web.HTTPNotFound()
    previous=cfg.get(field,{})
    cfg[field]=changes
    try:
        ai.save()
    except Exception:
        cfg[field]=previous
        raise
    return out

def stats():
    out={}
    for path,key,scale in [('/sys/class/thermal/thermal_zone*/temp','temp',1000),('/sys/class/drm/card*/device/gpu_busy_percent','gpu',1)]:
        try:
            values=[int(p.read_text())/scale for p in Path('/').glob(path[1:]) if p.is_file()]
            if values:
                out[key]=round(max(values),1)
        except (ValueError,OSError):
            pass
    return out

def issues(ai):
    v=ai.vision
    result=[]
    if any(c.get('mode')=='continuous' for _,c in v.configured()) and not v.storage_root():
        result.append('Disco non disponibile o pieno')
    for cid,c in v.configured():
        r=ai.runtime.get(cid,{})
        err=[]
        if ai.config['enabled'] and ai.cam_config(cid)['detect']:
            if not r.get('watching') or time.time()*1000-r.get('last_infer',0)>60000:
                err.append('AI senza analisi')
        if c.get('mode')=='continuous' and not v.writing_video(cid):
            err.append('registrazione ferma')
        if c.get('mode')!='off' and v._audio_cache.get(cid,(0,None))[1] is False:
            err.append('traccia audio assente')
        if err:
            result.append(c['name']+' · '+', '.join(err))
    return result

async def monitor(ai):
    v=ai.vision
    await asyncio.sleep(90)
    prev=set()
    sent=False
    while True:
        current=set(issues(ai))
        warnings=sorted(current & prev)
        prev=current
        if warnings!=getattr(ai,'notified',[]) and (sent or warnings):
            payload={'notification_id':'eac_vision_centrale'}
            if warnings:
                payload.update(title='EAC Vision · Stato del sistema',message='\n'.join(warnings))
            async with v.session.post(core.HA_REST+'/services/persistent_notification/'+('create' if warnings else 'dismiss'),
                    headers={'Authorization':'Bearer '+v.token},json=payload,timeout=8) as response:
                if response.status<300:
                    ai.notified=warnings
                    sent=bool(warnings)
        await asyncio.sleep(30)

def snapshot(ai,user):
    v=ai.vision
    status=v.status()
    state=ai.state()
    admin=user is None
    cams=[]
    for c in status['cameras']:
        cid=c['id']
        r=state['cams'].get(cid,{})
        cams.append(dict(id=cid,name=c['name'],online=c['online'],video=int((time.time()-time.monotonic()+v.frames_at[cid])*1000) if cid in v.frames_at and cid in v.recorders else r.get('last_frame'),
            infer=r.get('last_infer'),detect=r.get('detect'),recording=c['recording'],audio=c['recorded_audio'],
            zone=bool(r.get('zone')),opts=ai.config.get('areas',{}).get(cid,{}),active=allowed(ai,cid)))
    storage=status['storage']
    rate=getattr(v,'centre_rate',0)
    usable=max(0,(storage['free_gb'] or 0)-(storage['reserve_gb'] or 0))
    return dict(os=False,admin=admin,rights=list(RIGHTS) if admin else user['rights'],
        users=list(ai.config.get('members',{}).values()) if admin else [],cams=cams,mode=mode(ai),
        cpu=status['app_cpu_percent'],ram=status['app_memory_mb'],free=storage['free_gb'],
        total=storage['total_gb'],keep=status['retention_days'],ready=storage['ready'],
        days=round(usable/rate,1) if rate else None,warnings=issues(ai),**stats())

def measured(v,cid,root,name):
    # Reuse completed clip callbacks. No scan and no sampling of video.
    samples=vars(v).setdefault('centre_samples',{})
    now=time.monotonic()
    t,prev,first,size=samples.get(cid,(now,None,now,0))
    if prev and prev!=name and now-t<650:
        try:
            size+=(root/cid/prev).stat().st_size
        except OSError:
            pass
    elif now-t>=650:
        first,size=now,0
    samples[cid]=(now,name,first,size)
    rates=[n*86400/1024**3/(end-start) for c,(end,_,start,n) in samples.items()
           if c in v.recorders and end-start>=120 and now-end<650 and n]
    v.centre_rate=sum(rates) if len(rates)==len(v.recorders) else 0

def register(app, get_ai, lan=False):
    base='/eacnvr/' if lan else '/api/'
    async def page(req):
        return web.FileResponse(Path(__file__).parent/'web'/'centro.html',headers={'Referrer-Policy':'no-referrer'})
    async def handler(req):
        ai=get_ai(req)
        user=req.get('member')
        op=req.match_info['op']
        if req.method=='GET' and op=='status':
            return web.json_response(snapshot(ai,user))
        if req.method=='GET' and op=='search':
            day=req.query.get('day','')
            if not re.fullmatch(r'\d{4}-\d\d-\d\d',day):
                raise web.HTTPBadRequest()
            try:
                items=await asyncio.to_thread(ai.day_events,day,req.query.get('cam',''))
            except ValueError:
                raise web.HTTPBadRequest()
            corrections=ai.config.get('feedback',{})
            return web.json_response([dict(ev,wrong=ev['id'] in corrections) for ev in items])
        if req.method!='POST' or req.headers.get('X-EAC-Control')!='centre' or req.content_type!='application/json':
            raise web.HTTPForbidden()
        try:
            data=await req.json()
            return web.json_response(configure(ai,op,data,user is None))
        except (KeyError,ValueError,TypeError):
            raise web.HTTPBadRequest(text='Verifica i dati e le aree assegnate. Disattiva la protezione prima di modificare le aree.')
    async def update(req):
        path=core.DATA/'aggiornamenti'
        names={'list':'index.json','iphone':'iphone.ipa','android':'android.apk'}
        name=names.get(req.match_info['os'])
        if not name or not (path/name).is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path/name)
    app.router.add_get(base+'centro',page)
    app.router.add_get(base+'centre/{op}',handler)
    app.router.add_post(base+'centre/{op}',handler)
    app.router.add_get(base+'update/{os}',update)
