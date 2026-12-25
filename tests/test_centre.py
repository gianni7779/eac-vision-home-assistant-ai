from test_eac_pi import VisionTest as _Fixture
import json
from unittest.mock import patch
import unittest
import ai
import core
import centre
import time

class Centre(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=_Fixture.asyncSetUp
    asyncTearDown=_Fixture.asyncTearDown
    write_entries=_Fixture.write_entries

    async def test_admin_member_and_revocation(self):
        v=self.vision
        v.ai=ai.VisionAI(v)
        headers={'X-EAC-Control':'centre'}
        create='/api/centre/create'
        account={'name':'Operatore','rights':['live']}
        self.assertEqual((await self.ingress.post(create,json=account)).status,403)
        p=await self.ingress.post(create,json=account,headers=headers)
        code=(await p.json())['code']
        self.assertNotIn(code,v.ai.config_path.read_text())
        self.assertEqual((await self.lan.get('/eacnvr/centro?key='+code)).status,200)
        data=await (await self.lan.get('/eacnvr/centre/status?key='+code)).json()
        self.assertEqual(data['users'],[])
        self.assertFalse(data['admin'])
        self.assertNotIn(v.client_key,json.dumps(data))
        for endpoint in ['file','days','events','state','centre/search','notify','ptz','mp3/list']:
            self.assertEqual((await self.lan.get('/eacnvr/'+endpoint+'?key='+code)).status,403)
        for endpoint in ['create','save','mode']:
            self.assertEqual((await self.lan.post('/eacnvr/centre/'+endpoint+'?key='+code,json={},headers=headers)).status,403)
        uid=centre.member(v.ai,code)['id']
        await self.ingress.post('/api/centre/remove',json={'id':uid},headers=headers)
        self.assertEqual((await self.lan.get('/eacnvr/centro?key='+code)).status,403)

    async def test_profiles(self):
        v=self.vision
        a=ai.VisionAI(v)
        c=self.cid
        zone={'zone':[.1,.2,.3,.4]}
        centre.configure(a,'save',dict(id=c,area='Ingresso',custom=True,perimeter=True,start='22:00',end='06:00'),True)
        for m in ['perimeter','night','total','custom']:
            centre.configure(a,'mode',{'mode':m},True)
            self.assertEqual(centre.zone(a,zone),None if m=='total' else zone['zone'])
            self.assertEqual(centre.allowed(a,'other'),m in ['night','total'])
        for t in ['22:00','23:59','00:00','05:59']:
            self.assertTrue(centre.allowed(a,c,t))
        for t in ['06:00','21:59']:
            self.assertFalse(centre.allowed(a,c,t))
        with self.assertRaises(ValueError):
            centre.configure(a,'save',dict(id=c,area='Ingresso',start='22:00',end='06:00'),True)
        a.set_zones(False,from_ha=True)
        a.set_zones(True,from_ha=True)
        self.assertEqual(centre.mode(a),'night')
        centre.configure(a,'feedback',{'id':'event-abc','false':True},True)
        self.assertTrue(a.config['feedback']['event-abc'])
        centre.configure(a,'feedback',{'id':'event-abc','false':False},True)
        self.assertFalse(a.config['feedback'])

    async def test_archive(self):
        v=self.vision
        c=self.cid
        v.set_storage(str(core.MEDIA/'nas'),7,0)
        folder=v.storage_root()/c
        folder.mkdir(exist_ok=True)
        files=[folder/('2026-12-%02d_%02d-%02d-00.mp4'%(d,h,m)) for d in range(1,8) for h in range(24) for m in range(0,60,5)]
        for p in files:
            p.touch()
        v.recorders[c]=object()
        try:
            t=time.perf_counter()
            for _ in range(12):
                self.assertIn(files[-2],v.completed_recording_files(c,'2026-12-07'))
            baseline=time.perf_counter()-t
            t=time.perf_counter()
            with patch.object(core.os,'scandir',wraps=core.os.scandir) as scan:
                for _ in range(12):
                    self.assertTrue(v.playable(c,files[-2]))
                    self.assertFalse(v.playable(c,files[-1]))
                self.assertEqual(scan.call_count,1)
            print('Playback 2016 files / 12 reads, ms',round(1000*baseline,2),round(1000*(time.perf_counter()-t),2))
            with patch.object(core,'arrival_clock_file',return_value=False), patch.object(v,'completed_recording_files',side_effect=AssertionError):
                self.assertEqual(len(v.segments(c,'2026-12-07')),287)
                self.assertEqual(v.days(c)[0]['day'],'2026-12-07')
            future=folder/'2026-12-08_00-00-00.mp4'
            future.touch()
            v._playback_index.clear()
            self.assertTrue(v.playable(c,files[-1]))
            self.assertFalse(v.playable(c,future))
            files[-2].unlink()
            self.assertFalse(v.playable(c,files[-2]))
            self.assertFalse(v.playable(c,future))
        finally:
            v.recorders.pop(c,None)
del _Fixture
