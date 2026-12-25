import asyncio
import base64
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.environ.get("EAC_AI_APP_DIR", str(Path(__file__).resolve().parents[1] / "eac_vision_ai")))
import core
import ha_live


class HomeLive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        data = patch.object(core, "DATA", Path(self.home.name))
        data.start()
        self.addCleanup(data.stop)
        self.cid = "cam_0123456789ab"
        self.path = "/camera/" + self.cid + "/"
        self.key = ha_live.provision(self.cid)
        self.assertEqual(self.key, ha_live.provision(self.cid))
        self.auth = {"Authorization": "Basic " + base64.b64encode(
            (self.cid + ":" + self.key).encode()).decode()}
        self.v = SimpleNamespace(sources={self.cid:"onvif://camera"},
            ai=SimpleNamespace(preview_jpeg=AsyncMock(return_value=b"frame"),low_streams={}),
            config={"cameras":{self.cid:{}}}, relay=SimpleNamespace(returncode=None),
            speaker_pause={},recorder_audio_source={})
        self.http = TestClient(TestServer(ha_live.make_app(self.v,"127.0.0.1")))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)

    async def test_internal_read_only(self):
        url = self.path + "preview.jpg"
        self.assertEqual((await self.http.get(url)).status,401)
        self.assertEqual((await self.http.get(url+"?src=other",headers=self.auth)).status,403)
        self.assertEqual((await self.http.post(url,headers=self.auth)).status,405)
        self.assertEqual((await self.http.get(self.path+"talk",headers=self.auth)).status,404)
        self.assertEqual((await self.http.get("/api/status",headers=self.auth)).status,404)
        self.v.ai.preview_jpeg.assert_not_called()
        resp = await self.http.get(url, headers=self.auth)
        self.assertEqual(await resp.read(),b"frame")
        self.v.ai.preview_jpeg.assert_awaited_once_with(self.cid)

    async def test_peer_cannot_be_spoofed(self):
        async with TestClient(TestServer(ha_live.make_app(self.v, "172.30.32.1"))) as h:
            r = await h.get(self.path+"live.ts",headers=dict(self.auth,**{"X-Forwarded-For":"172.30.32.1"}))
            self.assertEqual(r.status,403)

    async def test_isolation_and_revocation(self):
        other = "cam_aaaaaaaaaaaa"
        ha_live.provision(other)
        self.assertEqual((await self.http.get("/camera/"+other+"/preview.jpg",headers=self.auth)).status,401)
        with self.assertRaises(ValueError):
            ha_live.provision("../../tmp")
        ha_live.share_path(self.cid).unlink()
        self.assertEqual((await self.http.get(self.path+"live.ts",headers=self.auth)).status,401)

    async def test_relay_unavailable_and_pause(self):
        self.v.relay = None
        self.assertEqual((await self.http.get(self.path+"live.ts",headers=self.auth)).status,503)
        self.v.relay = SimpleNamespace(returncode=None)
        self.v.speaker_pause[self.cid] = time.monotonic()+4
        self.assertEqual((await self.http.get(self.path+"live.ts",headers=self.auth)).status,503)

    async def test_remux_only_and_cleanup(self):
        session=SimpleNamespace(stdout=SimpleNamespace(read=AsyncMock(side_effect=[b"TS",b""])),
                                returncode=0,communicate=AsyncMock())
        with patch.object(asyncio,"create_subprocess_exec",return_value=session) as create:
            r=await self.http.get(self.path+"live.ts",headers=self.auth)
            self.assertEqual(await r.read(),b"TS")
            args=create.call_args.args
            self.assertIn(core.GO_RTSP + "/listen_" + self.cid + "_" + self.cid + "?video&audio=aac", args)
            self.assertEqual(args[args.index("-c")+1],"copy")
            self.assertNotIn(self.key,str(args))
            self.assertNotIn("speaker_",str(args))
            session.communicate.assert_awaited_once()
        self.assertIn("_ai_"+self.cid, " ".join(ha_live.live_args(self.cid,True)))

    def test_generic_initial_flow_schema(self):
        import ha_live_setup
        opts = ha_live_setup.source_options("example-eac-vision-ai", self.cid)
        # HA Generic accepts limit_refetch_to_url_change only in the options flow.
        self.assertEqual(set(opts), {"stream_source", "still_image_url", "username",
                                    "password", "advanced"})
        self.assertEqual(opts["advanced"], {"authentication": "basic", "framerate": 2,
                                             "verify_ssl": True})

    def test_setup_scopes_credentials(self):
        import ha_live_setup
        host="example-eac-vision-ai"
        opts=ha_live_setup.source_options(host, self.cid)
        self.assertEqual(opts["password"], self.key)
        self.assertEqual(opts["username"], self.cid)
        for k in ("stream_source","still_image_url"):
            self.assertTrue(opts[k].startswith("http://"+host+":18098/camera/"+self.cid+"/"))
            self.assertNotIn(self.key,opts[k])
        other=ha_live_setup.source_options(host,"cam_aaaaaaaaaaaa")
        self.assertNotEqual(other["password"],self.key)
        for name in ("public.example", "bad@"+host,"/invalid/"+host):
            with self.assertRaises(ha_live_setup.SetupError):
                ha_live_setup.source_options(name, self.cid)
