import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.environ.get("EAC_AI_APP_DIR", str(Path(__file__).resolve().parents[1] / "eac_vision_ai")))
import core
import server
import ai
import backfill
import resume_backfill
import numpy as np


class VisionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        core.DATA = root / "data"
        core.MEDIA = root / "media"
        core.HA_CONFIG = root / "homeassistant"
        (core.HA_CONFIG / ".storage").mkdir(parents=True)
        self.entries_path = core.HA_CONFIG / ".storage" / "core.config_entries"
        self.entry = {"entry_id": "front-entry", "domain": "onvif", "data": {
            "host": "192.168.1.50", "port": 80, "username": "u@ser", "password": "p:a@ss",
        }}
        self.write_entries()
        core.MEDIA.mkdir()
        (core.MEDIA / "nas").mkdir()
        os.environ["EAC_DEV"] = "1"
        self.vision = core.Vision()
        self.vision.registry = [
            {"entity_id": "camera.front", "platform": "onvif", "device_id": "dev1",
             "config_entry_id": "front-entry", "unique_id": "mac#profile_main"},
            {"entity_id": "binary_sensor.front_motion", "platform": "onvif", "device_id": "dev1"},
            {"entity_id": "camera.other", "platform": "generic", "device_id": "dev2"},
        ]
        self.vision.states = {
            "camera.front": {"entity_id": "camera.front", "attributes": {"friendly_name": "Ingresso"}},
            "binary_sensor.front_motion": {"entity_id": "binary_sensor.front_motion", "state": "off", "attributes": {"device_class": "motion"}},
            "camera.other": {"entity_id": "camera.other", "attributes": {}},
        }
        self.vision.sync_discovery()
        self.cid = core.camera_id("camera.front")
        async def no_restart():
            pass
        self.vision.restart_relay = no_restart
        self.ingress = TestClient(TestServer(server.make_ingress(self.vision)))
        self.lan = TestClient(TestServer(server.make_lan(self.vision)))
        await self.ingress.start_server()
        await self.lan.start_server()

    def write_entries(self):
        self.entries_path.write_text(json.dumps({"data": {"entries": [self.entry]}}), encoding="utf-8")

    async def asyncTearDown(self):
        await self.vision.noise.stop()
        await self.lan.close()
        await self.ingress.close()
        self.temp.cleanup()
        os.environ.pop("EAC_DEV", None)

    async def test_view_order_is_saved_and_shared_with_clients(self):
        second = core.camera_id("camera.back")
        self.vision.config["cameras"][second] = {"entity_id": "camera.back", "name": "Retro", "mode": "off"}
        self.vision.sources[second] = "onvif://camera-back"
        self.vision.discovered.append({"id": second, "entity_id": "camera.back", "name": "Retro"})
        self.vision.config["selected"].append(second)
        self.vision.save()

        order = [second, self.cid]
        response = await self.ingress.post("/api/view/order", json={"order": order})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())["selected_order"], order)
        self.assertEqual((await (await self.ingress.get("/api/status")).json())["selected_order"], order)
        key = self.vision.client_key
        views = await (await self.lan.get("/eacnvr/views?key=" + key)).json()
        self.assertEqual(views[0]["slots"], order)
        self.assertEqual(json.loads(self.vision.config_path.read_text(encoding="utf-8"))["selected"], order)

        for invalid in ([self.cid, self.cid], [second, "unknown"], [second]):
            response = await self.ingress.post("/api/view/order", json={"order": invalid})
            self.assertEqual(response.status, 400)
            self.assertEqual(self.vision.config["selected"], order)

    async def test_cancello_grande_mainstream_is_primary(self):
        gate = core.camera_id("camera.gate")
        self.vision.config["cameras"][gate] = {
            "entity_id": "camera.gate",
            "name": "CANCELLO GRANDE mainStream",
            "mode": "continuous",
        }
        order = [self.cid, gate]
        self.assertEqual(server.primary_camera_order(self.vision, order), [gate, self.cid])

    async def test_mjpeg_shared_startup_switch_and_cleanup(self):
        v = self.vision
        v.sources[self.cid] = "test"
        v.ai = SimpleNamespace(low_streams={})
        calls = []

        class Fake:
            returncode = None
            def __init__(self):
                self.stdout = asyncio.StreamReader()
            def kill(self):
                self.returncode = -9
            async def communicate(self):
                pass

        async def spawn(*args, **kwargs):
            proc = Fake()
            calls.append((args, proc))
            return proc

        async def until(predicate):
            async with asyncio.timeout(4):
                while not predicate():
                    await asyncio.sleep(.01)

        with patch.object(asyncio, "create_subprocess_exec", spawn):
            a = await self.ingress.get("/api/mjpeg?cam=" + self.cid + "&sub=1")
            b = await self.lan.get("/eacnvr/mjpeg?cam=" + self.cid + "&key=" + v.client_key)
            self.assertEqual((a.status, b.status), (200, 200))
            self.assertEqual(len(calls), 1)
            args, proc = calls[0]
            self.assertIn("fps=5,scale=-2:360:flags=bilinear", args)
            v.ai.low_streams[self.cid] = "ai_" + self.cid
            proc.stdout.feed_data(b"\xff\xd8A\xff\xd9")
            await until(lambda: len(calls) == 2)
            self.assertIsNotNone(proc.returncode)
            self.assertIn("ai_" + self.cid, " ".join(calls[1][0]))
            async with asyncio.timeout(3):
                for r in (a, b):
                    self.assertIn(b"Content-Length: 5", await r.content.readuntil(b"\xff\xd9"))
                a.close()
                calls[1][1].stdout.feed_data(b"bad\xff")
                await asyncio.sleep(.03)
                calls[1][1].stdout.feed_data(b"\xd8B\xff\xd9")
                self.assertIn(b"\xd8B", await b.content.readuntil(b"\xff\xd9"))
                b.close()
            await until(lambda: not v.tile_relays and calls[1][1].returncode is not None)

    async def test_mjpeg_falls_back_without_changing_ai(self):
        v = self.vision
        v.sources[self.cid] = "test"
        v.ai = SimpleNamespace(low_streams={self.cid: "low"})
        calls = []
        async def fail(relay, stream, hw, *args):
            calls.append((stream, hw))
            raise EOFError
        with patch.object(server.TileRelay, "encode", fail), patch.object(server, "hw_decode_args", return_value=["vaapi"]):
            relay = server.TileRelay(v, self.cid, 360, 5, True)
            relay.clients.add(asyncio.Queue(1))
            await asyncio.wait_for(relay.task, 1)
            self.assertEqual(calls, [("low", True), ("low", False), (self.cid, False)])
            self.assertEqual(v.ai.low_streams[self.cid], "low")

    async def test_ingress_mjpeg_fallback_rejects_unknown_camera(self):
        response = await self.ingress.get("/api/mjpeg?cam=unknown")
        self.assertEqual(response.status, 404)

    async def test_apps_can_move_cameras_in_the_shared_view(self):
        extra = []
        for entity, name in (("camera.back", "Retro"), ("camera.side", "Lato")):
            cid = core.camera_id(entity)
            self.vision.config["cameras"][cid] = {"entity_id": entity, "name": name, "mode": "off"}
            self.vision.sources[cid] = "onvif://" + entity
            self.vision.discovered.append({"id": cid, "entity_id": entity, "name": name})
            self.vision.config["selected"].append(cid)
            extra.append(cid)
        second, third = extra
        self.vision.config["views"] = [{"id": "principale_7", "name": "Principale", "layout": "L7",
                                        "slots": [self.cid, second, third, None, None, None, None]}]
        self.vision.save()
        key = self.vision.client_key
        path = "/eacnvr/view/order?key=" + key
        # si possono solo scambiare le stesse telecamere della vista
        for bad in ([second, third], [second, third, self.cid, "unknown", None, None, None], [second, third, self.cid, None, None, None]):
            response = await self.lan.post(path, json={"id": "principale_7", "slots": bad})
            self.assertEqual(response.status, 400)
        response = await self.lan.post(path, json={"id": "nope", "slots": [third, second, self.cid, None, None, None, None]})
        self.assertEqual(response.status, 404)
        moved = [third, None, self.cid, second, None, None, None]
        response = await self.lan.post(path, json={"id": "principale_7", "slots": moved})
        self.assertEqual(response.status, 200, await response.text())
        views = await (await self.lan.get("/eacnvr/views?key=" + key)).json()
        self.assertEqual(views[0]["slots"], moved)
        # anche la vista principale (quella automatica): segue l'ordine delle telecamere scelte
        response = await self.lan.post(path, json={"id": "principale", "slots": [second, third, self.cid]})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.vision.config["selected"], [second, third, self.cid])
        self.assertEqual((await (await self.lan.get("/eacnvr/views?key=" + key)).json())[1]["slots"], [second, third, self.cid])
        # senza la chiave non si cambia niente
        response = await self.lan.post("/eacnvr/view/order", json={"id": "principale_7", "slots": [self.cid, second, third]})
        self.assertEqual(response.status, 403)
        self.assertEqual(self.vision.config["views"][0]["slots"], moved)

    async def test_ai_settings_endpoint_requires_client_key(self):
        path = "/eacnvr/ai/config"
        body = {"cam": self.cid, "veicolo": False}
        denied = await self.lan.post(path, json=body)
        self.assertEqual(denied.status, 403)
        with patch.object(server, "ai_of", return_value=SimpleNamespace(set=lambda value: value)):
            allowed = await self.lan.post(path + "?key=" + self.vision.client_key, json=body)
            self.assertEqual(allowed.status, 200)
            self.assertEqual(await allowed.json(), body)

    async def test_ai_accepts_six_cameras_with_per_camera_disable(self):
        self.vision.ai = ai.VisionAI(self.vision)
        response = await self.ingress.post("/api/ai/config", json={"max_cameras": 6})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["max_cameras"], 6)
        response = await self.ingress.post("/api/ai/config", json={"cam": self.cid, "detect": False})
        self.assertEqual(response.status, 200)
        self.assertFalse((await response.json())["cams"][self.cid]["detect"])
        response = await self.ingress.post("/api/ai/config", json={"cam": self.cid, "idle_interval_ms": 4000})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["cams"][self.cid]["idle_interval_ms"], 4000)

    async def test_focused_backfill_checks_still_frames_without_motion(self):
        class NoDetections:
            calls = 0
            def infer(self, _frame):
                self.calls += 1
                return []

        detector = NoDetections()
        scan = backfill.CameraScan(self.cid, "Ingresso", {}, detector,
                                   "2026-12-04", Path(self.temp.name), [], force_every_ms=2000)
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        for at in (0, 1000, 2000, 3000, 4000):
            scan.observe(frame, at)
        self.assertEqual(detector.calls, 2)

    async def test_stationary_vehicle_does_not_inherit_distant_motion(self):
        mask = np.zeros((90, 160), dtype=bool)
        vehicle = [0.65, 0.3, 0.2, 0.3]
        mask[10:20, 10:30] = True
        self.assertFalse(ai.moving_in_box(mask, vehicle))
        mask[40:46, 115:122] = True
        self.assertTrue(ai.moving_in_box(mask, vehicle))

    async def test_low_confidence_person_requires_local_motion(self):
        mask = np.zeros((90, 160), dtype=bool)
        box = [.6, .3, .2, .4]
        mask[10:20, 10:30] = True
        tentative = {"label": "persona", "score": .44, "box": box}
        self.assertFalse(ai.relevant_motion("persona", tentative, mask))
        mask[40:48, 105:115] = True
        self.assertTrue(ai.relevant_motion("persona", tentative, mask))
        mask[:] = False
        self.assertTrue(ai.relevant_motion("persona", {**tentative, "score": .62}, mask))

    async def test_rotating_fan_does_not_create_person_event(self):
        self.vision.ai = ai.VisionAI(self.vision)
        detector = self.vision.ai
        detector.runtime[self.cid] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        # Boxes measured from repeated Sottotenda fan events on 6 December.
        boxes = ([.8723, .2912, .0826, .2389],
                 [.8933, .2930, .0595, .2310],
                 [.8977, .2935, .0558, .2248])
        for index, box in enumerate(boxes):
            detector.follow(self.cid, frame, mask, at + index * 400,
                            [{"label": "persona", "score": .50, "box": box}])
        self.assertEqual(detector.events(), [])

    async def test_low_confidence_person_walking_still_creates_event(self):
        self.vision.ai = ai.VisionAI(self.vision)
        detector = self.vision.ai
        detector.runtime[self.cid] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        for index, x in enumerate((.20, .22, .25)):
            detector.follow(self.cid, frame, mask, at + index * 400,
                            [{"label": "persona", "score": .50, "box": [x, .1, .2, .7]}])
        self.assertEqual(len(detector.events()), 1)

    async def test_person_static_box_ignores_motion_elsewhere(self):
        detector = self.fresh_detector()
        frame = np.zeros((360, 640, 3), np.uint8)
        mask = np.zeros((90, 160), bool)
        mask[:12, :14] = True
        at = int(time.time() * 1000)
        for i in range(6):
            obj = dict(label="persona", score=.76, box=[.45 + .001*(i%2), .6, .07, .19])
            detector.follow(self.cid, frame, mask, at + i * 1200, [obj])
        self.assertFalse(detector.events())
        self.assertFalse(detector.alert_page(0, 100))
        # A real arrival at the same spot is still eligible immediately.
        mask[56:69, 74:81] = True
        detector.follow(self.cid, frame, mask, at + 7200, [obj])
        self.assertEqual(len(detector.events()), 1)

    async def test_person_fixed_boxes_cannot_share_motion(self):
        detector = self.fresh_detector()
        frame = np.zeros((360, 640, 3), np.uint8)
        mask = np.zeros((90, 160), bool)
        at = int(time.time()*1000)
        for i, x in enumerate((.1, .1, .6, .1, .6)):
            obj = dict(label="persona", score=.87, box=[x, .3, .1, .29])
            detector.follow(self.cid, frame, mask, at + i * 500, [obj])
        self.assertFalse(detector.events())

    async def test_person_moving_beats_unrelated_static_box(self):
        detector = self.fresh_detector()
        mask = np.zeros((90, 160), bool)
        mask[20:40, 100:120] = True
        person = dict(label="persona", score=.78, box=[.6, .1, .2, .7])
        fixed = dict(label="persona", score=.92, box=[.1, .1, .2, .7])
        detector.follow(self.cid, np.zeros((360, 640, 3), np.uint8), mask,
                        int(time.time()*1000), [fixed, person])
        self.assertEqual([e["box"] for e in detector.events()], [person["box"]])

    def fresh_detector(self):
        self.vision.ai = ai.VisionAI(self.vision)
        detector = self.vision.ai
        detector.runtime[self.cid] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
        detector.second_look = lambda frame, det: det
        return detector

    async def test_clear_person_close_to_camera_opens_event_at_first_look(self):
        # 13 dicembre, Entrata 01:33: persona vicina vista una volta sola perche' la camera veniva
        # analizzata ogni ~3 s. Una persona evidente che si muove apre l'evento subito.
        detector = self.fresh_detector()
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        detector.follow(self.cid, np.zeros((360, 640, 3), np.uint8), mask, at,
                        [{"label": "persona", "score": .78, "box": [.3, .05, .25, .9], "cls": 0}])
        self.assertEqual([e["label"] for e in detector.events()], ["persona"])

    async def test_second_confirmation_can_arrive_after_four_seconds(self):
        detector = self.fresh_detector()
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        for index, x in enumerate((.2, .3)):
            detector.follow(self.cid, np.zeros((360, 640, 3), np.uint8), mask, at + index * 4500,
                            [{"label": "persona", "score": .62, "box": [x, .1, .2, .7], "cls": 0}])
        self.assertEqual(len(detector.events()), 1)

    async def test_person_is_not_swallowed_by_running_vehicle_event(self):
        detector = self.fresh_detector()
        mask = np.ones((90, 160), dtype=bool)
        frame = np.zeros((360, 640, 3), np.uint8)
        at = int(time.time() * 1000)
        for index, x in enumerate((.20, .26, .32)):
            detector.follow(self.cid, frame, mask, at + index * 400,
                            [{"label": "veicolo", "score": .8, "box": [x, .4, .4, .3], "cls": 2}])
        self.assertEqual([e["label"] for e in detector.events()], ["veicolo"])
        for index, x in enumerate((.40, .44, .48)):
            detector.follow(self.cid, frame, mask, at + 2000 + index * 400,
                            [{"label": "persona", "score": .66, "box": [x, .2, .1, .5], "cls": 0}])
        self.assertEqual(sorted(e["label"] for e in detector.events()), ["persona", "veicolo"])

    async def test_person_seen_also_as_vehicle_is_only_a_person(self):
        person = {"label": "persona", "score": .55, "box": [.40, .20, .10, .55], "cls": 0}
        motorbike = {"label": "veicolo", "score": .60, "box": [.39, .35, .13, .40], "cls": 3}
        car_shape = {"label": "veicolo", "score": .58, "box": [.395, .21, .11, .52], "cls": 2}
        parked_car = {"label": "veicolo", "score": .8, "box": [.70, .50, .25, .20], "cls": 2}
        kept = ai.prefer_people([person, motorbike, car_shape, parked_car])
        self.assertEqual(kept, [person, parked_car])
        detector = self.fresh_detector()
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        for index, x in enumerate((.40, .43, .46)):
            detector.follow(self.cid, np.zeros((360, 640, 3), np.uint8), mask, at + index * 400,
                            [{**person, "box": [x, .2, .1, .55]}, {**car_shape, "box": [x - .005, .21, .11, .52]}])
        self.assertEqual([e["label"] for e in detector.events()], ["persona"])

    async def test_close_look_turns_night_vehicle_into_person(self):
        det = {"label": "veicolo", "score": .55, "box": [.4, .2, .1, .5], "cls": 2}
        near = [{"label": "veicolo", "score": .5, "box": [.4, .2, .1, .5]},
                {"label": "persona", "score": .6, "box": [.41, .2, .09, .5]}]
        self.assertEqual(ai.pick_verified(det, near)["label"], "persona")
        wide_car = {"label": "veicolo", "score": .8, "box": [.3, .4, .4, .3], "cls": 2}
        near = [{"label": "veicolo", "score": .8, "box": [.3, .4, .4, .3]},
                {"label": "persona", "score": .3, "box": [.35, .4, .05, .2]}]
        self.assertEqual(ai.pick_verified(wide_car, near)["label"], "veicolo")

    async def test_camera_with_object_to_confirm_is_analysed_first(self):
        detector = self.fresh_detector()
        frame = np.zeros((360, 640, 3), np.uint8)
        mask = np.zeros((90, 160), dtype=bool)
        detector.runtime["other"] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
        detector.pending = {"other": (frame, mask, 1000, False), self.cid: (frame, mask, 2000, False)}
        self.assertEqual(detector.next_pending(), "other")
        detector.runtime[self.cid]["tracks"]["persona"] = {"hits": 1, "event": None}
        self.assertEqual(detector.next_pending(), self.cid)
        detector.runtime[self.cid]["tracks"]["persona"]["hits"] = 6
        self.assertEqual(detector.next_pending(), "other")

    async def test_quiet_camera_is_sampled_without_alerting_on_static_person(self):
        ffmpeg_args = ai.ai_ffmpeg_args("rtsp://127.0.0.1/example")
        self.assertIn("fps=3", ffmpeg_args[ffmpeg_args.index("-vf") + 1])
        self.assertTrue(ai.should_queue_frame(False, 1000, 2500))
        self.assertFalse(ai.should_queue_frame(False, 1000, 2400))
        self.assertFalse(ai.should_queue_frame(False, 1000, 2500, 4000))
        self.assertTrue(ai.should_queue_frame(False, 1000, 5000, 4000))
        self.assertTrue(ai.should_queue_frame(True, 1000, 1333))
        self.vision.ai = ai.VisionAI(self.vision)
        detector = self.vision.ai
        detector.runtime[self.cid] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.zeros((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        still = [{"label": "persona", "score": .85, "box": [.2, .1, .2, .5]}]
        for offset in (0, 1500, 3000):
            detector.follow(self.cid, frame, mask, at + offset, still, idle=True)
        self.assertEqual(detector.events(), [])
        walking = [{"label": "persona", "score": .85, "box": [.24, .1, .2, .5]}]
        detector.follow(self.cid, frame, mask, at + 4500, walking, idle=True)
        walking = [{"label": "persona", "score": .85, "box": [.28, .1, .2, .5]}]
        detector.follow(self.cid, frame, mask, at + 6000, walking, idle=True)
        self.assertEqual(len(detector.events()), 1)

    async def test_backfill_rejects_stationary_fan_person_event(self):
        class FanDetector:
            def infer(self, _frame):
                return [{"label": "persona", "score": .52,
                         "box": [.89, .29, .06, .23]}]

        root = Path(self.temp.name)
        scan = backfill.CameraScan(self.cid, "Sottotenda", {}, FanDetector(),
                                   "2026-12-04", root, [])
        scan.observe(np.zeros((360, 640, 3), dtype=np.uint8), 0)
        for at, x in ((500, 568), (1000, 575), (1500, 570)):
            frame = np.zeros((360, 640, 3), dtype=np.uint8)
            frame[120:155, x:x + 15] = 255
            scan.observe(frame, at)
        scan.finish()
        self.assertEqual(scan.new_events, 0)

    async def test_restart_resumes_focused_scan_before_general_scan(self):
        root = Path(self.temp.name)
        today = time.strftime("%Y-%m-%d")
        (root / f"ai_backfill_{today}.json").write_text('{"finished":false}')
        (root / f"ai_backfill_detail_17-24_{today}.json").write_text('{"finished":false}')
        with patch.object(resume_backfill, "DATA", root):
            jobs = resume_backfill.pending_jobs()
        self.assertEqual(len(jobs), 2)
        self.assertIn("--rescan", jobs[0][1])
        self.assertNotIn("--rescan", jobs[1][1])

    async def test_restart_prioritizes_entrance_evening_over_other_archives(self):
        root = Path(self.temp.name)
        today = time.strftime("%Y-%m-%d")
        (root / f"ai_backfill_{today}.json").write_text('{"finished":false}')
        for hours in ("00-17", "17-24"):
            (root / f"ai_backfill_camera_{self.cid}_detail_{hours}_{today}.json").write_text('{"finished":false}')
        with patch.object(resume_backfill, "DATA", root):
            jobs = resume_backfill.pending_jobs()
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0][1][jobs[0][1].index("--from-hour") + 1], "17")
        self.assertEqual(jobs[1][1][jobs[1][1].index("--from-hour") + 1], "0")
        self.assertEqual(jobs[0][1][jobs[0][1].index("--camera") + 1], self.cid)
        self.assertTrue(all("--camera" in job[1] for job in jobs))

    async def test_onvif_import_storage_and_nvr_contract(self):
        response = await self.ingress.get("/api/status")
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertEqual(len(data["cameras"]), 1)
        self.assertEqual(data["cameras"][0]["motion_entity"], "binary_sensor.front_motion")
        self.assertNotIn("source", data["cameras"][0])
        self.assertEqual(data["source_error"], "")
        self.assertEqual(self.vision.sources[self.cid],
                         "onvif://u%40ser:p%3Aa%40ss@192.168.1.50:80?subtype=profile_main")
        self.assertNotIn("p:a@ss", json.dumps(data))
        self.assertNotIn("source", self.vision.config["cameras"][self.cid])
        response = await self.lan.get("/eacnvr/info")
        info = await response.json()
        self.assertEqual(info["app"], "EAC Vision NVR")
        self.assertEqual(info["name"], "EAC Vision AI Home Assistant")
        self.assertEqual(info["version"], core.APP_VERSION)
        denied = await self.lan.get("/eacnvr/cameras", headers={"Origin": "http://localhost"})
        self.assertEqual(denied.status, 403)
        self.assertEqual(denied.headers.get("Access-Control-Allow-Origin"), "*")
        self.assertEqual((await self.ingress.get("/web/icon.png")).status, 200)
        self.assertEqual((await self.ingress.get("/web/dashboard.css")).status, 200)

        forbidden = await self.ingress.post("/api/cameras/" + self.cid, json={"source": "rtsp://example"})
        self.assertEqual(forbidden.status, 400)
        response = await self.ingress.post("/api/cameras/" + self.cid, json={"selected": True})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())["mode"], "continuous")
        key = self.vision.client_key
        cams = await (await self.lan.get("/eacnvr/cameras?key=" + key)).json()
        self.assertEqual(cams["cams"][0]["name"], "Ingresso")
        self.assertTrue(cams["cams"][0]["mjpeg"])
        self.assertFalse(cams["mosaic"])
        views = await (await self.lan.get("/eacnvr/views?key=" + key)).json()
        self.assertEqual(views[0]["slots"], [self.cid])

        response = await self.ingress.post("/api/storage", json={
            "path": str(core.MEDIA / "nas"), "retention_days": 7, "max_gb": 25,
        })
        self.assertEqual(response.status, 200, await response.text())
        self.assertTrue((await response.json())["ready"])
        folder = core.MEDIA / "nas" / self.cid
        folder.mkdir()
        (folder / "2026-11-22_12-00-00.mp4").write_bytes(b"demo")
        days = await (await self.lan.get(f"/eacnvr/days?cam={self.cid}&key={key}")).json()
        self.assertEqual(days, [{"day": "2026-11-22"}])
        segments = await (await self.lan.get(f"/eacnvr/segments?cam={self.cid}&day=2026-11-22&key={key}")).json()
        self.assertEqual(len(segments), 1)
        self.assertTrue(segments[0]["url"].startswith("/eacnvr/file?"))
        file_response = await self.lan.get(segments[0]["url"] + "&key=" + key)
        self.assertEqual(file_response.status, 200)
        self.assertEqual(await file_response.read(), b"demo")
        ranged = await self.lan.get(segments[0]["url"] + "&key=" + key, headers={"Range": "bytes=1-2"})
        self.assertEqual(ranged.status, 206)
        self.assertEqual(await ranged.read(), b"em")
        (core.MEDIA / "nas" / ".eacvision-storage-id").unlink()
        self.assertIsNone(self.vision.storage_root())
        disabled = await self.ingress.post("/api/cameras/" + self.cid, json={"mode": "off", "selected": False})
        self.assertEqual(disabled.status, 200)
        self.assertTrue((await disabled.json())["has_source"])
        self.assertFalse((await disabled.json())["selected"])

    async def test_ai_prefers_named_low_stream_and_probes_other_profiles(self):
        source = self.vision.sources[self.cid]
        base = source.split("?", 1)[0]
        profiles = {"sources": [
            {"name": "main", "url": base + "?subtype=profile_main"},
            {"name": "low", "url": base + "?subtype=subStream"},
            {"name": "snapshot", "url": base + "?subtype=subStream&snapshot"},
        ]}
        self.assertEqual(ai.substream_sources(source, profiles), [base + "?subtype=subStream"])
        self.assertEqual(ai.substream_sources(source, {"sources": [
            {"url": base + "?subtype=profile_2"},
            {"url": "onvif://other:password@192.168.1.99:80?subtype=subStream"},
        ]}), [base + "?subtype=profile_2"])

    async def test_existing_motion_configuration_moves_to_h24(self):
        cid = self.cid
        core.atomic_json(core.DATA / "vision.json", {"cameras": {cid: {
            "entity_id": "camera.front", "name": "Ingresso", "source": "rtsp://192.168.1.50/stream1", "mode": "motion",
        }}})
        migrated = core.Vision()
        self.assertEqual(migrated.config["cameras"][cid]["mode"], "continuous")
        self.assertNotIn("source", migrated.config["cameras"][cid])

    async def test_client_key_and_live_names(self):
        self.assertEqual(self.vision.config["retention_days"], 3)
        old = self.vision.client_key
        invalid = await self.ingress.post("/api/client-key", json={"key": "abc"})
        self.assertEqual(invalid.status, 400)
        self.assertEqual(self.vision.client_key, old)
        changed = await self.ingress.post("/api/client-key", json={"key": "MioCodice-1234"})
        self.assertEqual(changed.status, 200)
        self.assertEqual(self.vision.secret_path.read_text(), "MioCodice-1234")
        self.assertEqual((await self.lan.get("/eacnvr/cameras?key=" + old)).status, 403)
        self.assertEqual((await self.lan.get("/eacnvr/cameras?key=MioCodice-1234")).status, 200)
        self.assertEqual((await self.ingress.post("/api/view", json={"show_names": False})).status, 200)
        self.assertFalse((await (await self.ingress.get("/api/status")).json())["show_names"])
        self.assertFalse(core.Vision().config["show_names"])

    async def test_hls_playlist_keeps_client_auth_on_all_parts(self):
        playlist = '#EXTM3U\nhls/playlist.m3u8?id=ABCDEFGH\n#EXT-X-MAP:URI="init.mp4?id=ABCDEFGH"\nsegment.m4s?id=ABCDEFGH&n=1'
        result = server.rewrite_hls_playlist(playlist, "a-b_12345678")
        self.assertIn('hls/playlist.m3u8?id=ABCDEFGH&key=a-b_12345678', result)
        self.assertIn('URI="init.mp4?id=ABCDEFGH&key=a-b_12345678"', result)
        self.assertIn('segment.m4s?id=ABCDEFGH&n=1&key=a-b_12345678', result)
        denied = await self.lan.get('/eacnvr/hls.m3u8?src=' + self.cid)
        self.assertEqual(denied.status, 403)

    async def test_tones_match_only_real_transitions_and_stop_together(self):
        import wave
        c = self.vision.controls
        names = ["cam" + str(i) for i in range(7)]
        c.v.configured = lambda: [(n, {}) for n in names]
        c.quick = lambda n: {"siren":"siren." + n}
        sent = []
        async def send(dest, source):
            if source:
                with wave.open(source[7:].split("#")[0]) as tone:
                    self.assertEqual(tone.getnframes(), 60 * tone.getframerate())
                    self.assertNotEqual(tone.readframes(500), bytes(1000))
            sent.append((dest, bool(source)))
        c._speaker_command = send
        c.siren_change("siren.cam0", None, "on")
        c.siren_change("siren.cam0", "unavailable", "on")
        c.siren_change("siren.unrelated", "off", "on")
        self.assertFalse(c.tones)
        for n in names:
            c._talk_cache[n] = (time.monotonic(), "pcma")
            c.siren_change("siren." + n, "off", "on")
            c.siren_change("siren." + n, "off", "on")
        tasks = [task for _, task in c.tones.values()]
        await asyncio.sleep(0)
        self.assertEqual(len(sent), 7)
        c.siren_change("siren.cam0", "on", "off")
        c.stop_tones()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        self.assertFalse(c.tones)
        self.assertEqual(sorted(sent), sorted((n, on) for n in names for on in (True,False)))

    async def test_no_speaker_on_live_profiles(self):
        cid = self.cid
        relay = self.vision.relay_config()
        self.assertIn(self.vision.sources[cid] + "#backchannel=0", relay)
        self.assertIn("speaker_" + cid + ":", relay)
        self.assertIn("#backchannel=1#timeout=70", relay)
        self.assertIn("asetnsamples=n=160", relay)
        self.assertTrue(server.controls.speaker_source("test.wav", "pcmu").endswith("#audio=eac_pcmu"))
        c = self.vision.controls
        seen = []
        async def probe(dest):
            seen.append(dest)
            return "pcmu"
        c._speaker_codec = probe
        self.assertEqual(await c.probe_talk(cid), "pcmu")
        self.assertEqual(seen, ["speaker_" + cid])
        self.assertEqual(c.talk_dest[cid], "speaker_" + cid)

    async def test_saved_tracks_shared_no_autoplay_dedup_reload_and_stop(self):
        import music, base64
        p = self.vision.controls.music
        def link(action):
            return "/eacnvr/mp3/"+action+"?key="+self.vision.client_key
        header = {"X-EAC-Control":"mp3","Content-Type":"audio/mpeg",
                  "X-EAC-Name":base64.b64encode("../Caffè.mp3".encode()).decode()}
        self.assertEqual((await self.lan.get("/eacnvr/mp3/library")).status,403)
        self.assertEqual((await self.lan.post(link("upload"),data=b"test")).status,403)
        self.assertEqual((await self.ingress.post("/api/mp3/start")).status,403)
        with patch.object(music, "encode", side_effect=ValueError("MP3 non leggibile.")):
            self.assertEqual((await self.lan.post(link("upload"),headers=header,data=b"bad")).status,400)
        with patch.object(music, "encode", return_value=[b"silent"]*50) as validate:
            for client, path in [(self.lan,link("upload")), (self.ingress,"/api/mp3/upload")]:
                r = await client.post(path, headers=header, data=b"x"*1200000)
                self.assertEqual(r.status,200)
                data = await r.json()
                self.assertFalse(data["player"]["active"])
                self.assertEqual(len(data["tracks"]),1)
            validate.assert_awaited_once()
        self.assertIsNone(p.task)
        p.library = music.Library(p,core.DATA/"mp3-library")
        items = p.library.tracks()
        self.assertEqual(items[0]["name"],"Caffè.mp3")
        self.assertEqual((await (await self.lan.get(link("library"))).json())["tracks"],items)
        track = "&track="+items[0]["id"]
        async def post(action, args=track):
            return await self.lan.post(link(action)+args,headers=header)
        self.assertEqual((await post("start","&track=../bad")).status,404)
        async def wait_only():
            await p.stopped.wait()
            p.release()
            p.phase = "stopped"
        with patch.object(p,"run",side_effect=wait_only):
            for _ in range(2):
                self.assertEqual((await post("start")).status,200)
                self.assertFalse(p.allow_cloud)
                self.assertEqual(p.name,items[0]["name"])
                self.assertEqual((await post("start")).status,409)
                self.assertEqual((await post("remove")).status,409)
                self.assertEqual((await post("stop","&job=old")).status,409)
                self.assertFalse(p.gate.is_set())
                self.assertEqual((await post("stop","&job="+p.job)).status,200)
                await p.task
        self.assertEqual((await post("remove")).status,200)
        self.assertFalse(p.library.tracks())

    def test_mp3_volume_only_when_needed(self):
        import threading, music
        gate = threading.Event()
        with patch.object(music.ezspeaker, "inspect_level", side_effect=[
                {"level":100}, {"level":0,"writable":True}, {"level":100,"confirmed":True}, {}]) as inspect:
            for expected in [100,100,None]:
                self.assertEqual(music.maximum_volume("source","serial",gate),expected)
            self.assertEqual(inspect.call_args_list[2].kwargs, {"change":(0,100)})
            gate.set()
            self.assertIsNone(music.maximum_volume("source","serial",gate))
            self.assertEqual(inspect.call_count,4)

    async def test_music_web_only_and_no_play_on_upload(self):
        import music
        c = self.vision.controls
        p = c.music
        url = "/api/mp3/"
        headers = {"X-EAC-Control": "mp3"}
        self.assertEqual((await self.lan.post(url+"begin?key="+self.vision.client_key,
                                              headers=headers, json={"size":7})).status,405)
        self.assertEqual((await self.ingress.post(url+"begin",json={"size":7})).status,403)
        with patch.dict(os.environ, {"EAC_DEV":"0"}):
            self.assertEqual((await self.ingress.get(url+"status")).status,401)
            self.assertEqual((await self.ingress.post(url+"begin",headers=headers,json={"size":7})).status,401)
        for bad in (0,-1,music.LIMIT+1,True,"abc"):
            self.assertEqual((await self.ingress.post(url+"begin",headers=headers,json={"size":bad})).status,400)
        first = await self.ingress.post(url+"begin",headers=headers,json={"size":7})
        token = (await first.json())["id"]
        headers.update({"X-EAC-Job":token,"Content-Type":"audio/mpeg"})
        with patch.object(music,"encode",return_value=[b"frame"]) as prep, patch.object(c,"call") as call:
            data = url+"data?offset=0"
            self.assertEqual((await self.ingress.post(data,headers=headers,data=b"1234")).status,200)
            self.assertEqual((await self.ingress.post(data,headers=headers,data=b"1234")).status,400)
            self.assertEqual((await self.ingress.post(url+"play",headers=headers)).status,409)
            self.assertEqual((await self.ingress.post(url+"data?offset=4",headers=headers,data=b"567")).status,200)
            prep.assert_not_called()
            file = p.file
            await self.ingress.post(url+"stop",headers=headers)
            self.assertTrue(file.closed)
            self.assertEqual((await self.ingress.post(url+"play",headers=headers)).status,409)
            self.assertFalse(p.active)
            call.assert_not_called()

    async def test_music_independent_delivery_without_alarm_or_replay(self):
        import music
        c = self.vision.controls
        p = c.music
        names = ["cam"+str(i) for i in range(7)]
        c.v.configured = lambda: [(n,{"name":n}) for n in names]
        c.local_voice = lambda n: (n,"MOCK001")
        sent = []
        def deliver(src,*args,**kw):
            sent.append(src)
            if src in names[:3]:
                return "unopened","rifiutato"
            if src == names[3]:
                return "interrupted","interrotto"
            kw["on_first"]()
            return "sent","inviato"
        with patch.object(music,"encode",return_value=[b"frame"]*2) as prep, \
             patch.object(music.ezspeaker,"transmit",side_effect=deliver), \
             patch.object(c,"probe_talk",return_value="") as probe, patch.object(c,"call") as call, \
             patch.object(c,"start_tone") as tone:
            p.reserve(1)
            key = p.job
            p.append(key,"0",b"A")
            p.play(key)
            with self.assertRaises(web.HTTPConflict):
                p.play(key)
            with self.assertRaises(web.HTTPConflict):
                p.reserve(1)
            await p.task
            prep.assert_awaited_once()
            self.assertCountEqual(sent,names)
            self.assertCountEqual([c.args[0] for c in probe.await_args_list],names[:3])
            self.assertEqual(p.channels[names[3]]["state"],"Invio interrotto")
            self.assertIn("3 di 7",p.message)
            self.assertFalse(c.voices)
            self.assertIsNone(p.file)
            call.assert_not_called()
            tone.assert_not_called()

    async def test_music_interrupted_by_alarm_never_restarts(self):
        import music
        import threading
        c = self.vision.controls
        p = c.music
        c.v.configured = lambda: [(self.cid,{"name":"test"})]
        c.local_voice = lambda cid: ("local","MOCK00")
        c.quick = lambda cid: {"siren":"siren.front"}
        started = threading.Event()
        def transmit(src,serial,frames,gate,*args,**kwargs):
            started.set()
            gate.wait(2)
            return "stopped","stop"
        with patch.object(music,"encode",return_value=[b"mp3"]*100), \
             patch.object(music.ezspeaker,"transmit",side_effect=transmit) as play, \
             patch.object(c,"start_tone") as tone:
            p.reserve(1)
            p.append(p.job,"0",b"X")
            p.play(p.job)
            self.assertTrue(await asyncio.to_thread(started.wait,1))
            c.siren_change("siren.front","off","on")
            await asyncio.wait_for(p.task,1)
            tone.assert_called_once_with(self.cid)
            self.assertEqual(p.phase,"stopped")
            self.assertFalse(c.voices)
            self.assertTrue(p.gate.is_set())
            play.assert_called_once()
            with self.assertRaises(web.HTTPConflict):
                p.play(p.job)
            p.reserve(1)
            c.interrupt_music()
            self.assertIsNone(p.file)
            c.v.states["script.eac_vision_sirene"]={"state":"on"}
            with self.assertRaises(web.HTTPConflict):
                p.reserve(1)

    async def test_music_onvif_only_dedicated_path_and_manual_stop(self):
        import music
        c = self.vision.controls
        p = c.music
        c.v.configured=lambda:[(self.cid,{"name":"test"})]
        c.local_voice=lambda cid: None
        with patch.object(music,"encode",return_value=[b"frame"]*500), \
             patch.object(c,"probe_talk",return_value="pcmu"), \
             patch.object(c,"_speaker_command") as cmd:
            for dest in (self.cid, "speaker_"+self.cid):
                c.talk_dest[self.cid]=dest
                p.reserve(1)
                p.append(p.job,"0",b"A")
                p.play(p.job)
                if dest==self.cid:
                    await p.task
                    cmd.assert_not_awaited()
                    continue
                for i in range(100):
                    if cmd.called: break
                    await asyncio.sleep(.01)
                p.stop()
                await asyncio.wait_for(p.task,1)
                self.assertEqual(cmd.await_count,2)
                self.assertIn("track.aac",cmd.await_args_list[0].args[1])
                self.assertEqual(cmd.await_args.args,(dest,""))
                self.assertEqual(p.phase,"stopped")

    async def test_music_seven_delayed_calls_one_epoch(self):
        import music, time
        c = self.vision.controls
        p = c.music
        rows = [str(x) for x in range(7)]
        c.v.configured = lambda: [(n,{"name":n}) for n in rows]
        c.local_voice = lambda n: (n,"MOCK001")
        timeline = {n:[] for n in rows}
        frames = [bytes([j]) for j in range(8)]
        class Fake:
            def __init__(self,n,serial):
                self.n = n
            def open_talk(self,**kw):
                time.sleep(.045*int(self.n))
                return self
            def __enter__(self):
                return self
            def __exit__(self,*args):
                pass
            def send_audio(self,frame):
                if frame != music.QUIET:
                    timeline[self.n].append((time.monotonic(),frame))
        with patch.object(music,"encode",return_value=frames), patch.object(music.ezspeaker,"lan_client",Fake):
            p.reserve(1)
            p.append(p.job,"0",b"X")
            p.play(p.job)
            await asyncio.wait_for(p.task,5)
        self.assertIn("7 di 7",p.message)
        self.assertLess(p.status()["spread_ms"],55)
        for records in timeline.values():
            self.assertEqual([x[1] for x in records],frames)
        for i in [0,-1]:
            ticks = [records[i][0] for records in timeline.values()]
            self.assertLess(max(ticks)-min(ticks),.055)

    async def test_music_slow_camera_and_alarm_during_prepare(self):
        import music, threading, time
        for cancel in (False, True):
            event = threading.Event()
            clock = music.GroupClock(["a","b"],event,timeout=.13)
            seen = []
            ready = threading.Event()
            task = asyncio.create_task(asyncio.to_thread(
                clock.stream, "a", seen.append, [b"song"], b"quiet", lambda phase: ready.set()))
            self.assertTrue(await asyncio.to_thread(ready.wait,1))
            if cancel:
                event.set()
            result = await asyncio.wait_for(task,2)
            self.assertEqual(result[0],"stopped" if cancel else "sent")
            self.assertEqual(seen.count(b"song"), 0 if cancel else 1)
            self.assertFalse(clock.arrive("b"))

    async def test_music_cloud_choice_never_reused_or_used_after_sending(self):
        import music
        c = self.vision.controls
        p = c.music
        names = ["ok","rejected","partial"]
        c.v.configured = lambda: [(n,{"name":n}) for n in names]
        c.local_voice = lambda n: (n,"MOCK"+n)
        def direct(n,*args,**kw):
            return {"ok":"sent","rejected":"unopened","partial":"interrupted"}[n],""
        with self.assertRaises(web.HTTPBadRequest):
            p.reserve(1,"yes")
        with patch.object(music,"encode",return_value=[b"frame"]), \
                patch.object(music.ezspeaker,"transmit",side_effect=direct), \
                patch.object(c,"probe_talk",return_value=""), \
                patch.object(c,"_cloud_base",return_value=({},"https://apiieu.ezvizlife.com")), \
                patch.object(c,"cloud_session",return_value="mock") as session, \
                patch.object(music.music_cloud,"transmit",return_value=("sent","")) as cloud:
            for enabled in (False, True, False):
                cloud.reset_mock()
                session.reset_mock()
                if enabled:
                    p.reserve(1,True)
                else:
                    p.reserve(1)
                p.append(p.job,"0",b"X")
                p.play(p.job)
                await p.task
                self.assertEqual(cloud.call_count, int(enabled))
                self.assertEqual(session.await_count, int(enabled))
                if enabled:
                    self.assertEqual(cloud.call_args.args[2],"MOCKrejected")
                self.assertEqual(p.channels["partial"]["state"],"Invio interrotto")
        for base in ("http://apiieu.ezvizlife.com","https://apiieu.ezvizlife.com.invalid","https://example.net"):
            with self.assertRaises(ValueError):
                music.music_cloud.account_origin(base)

    def test_isapi_audio_channel_requires_single_enabled_output(self):
        parse = self.vision.controls.isapi_codec
        channel = b"<TwoWayAudioChannel><id>1</id><enabled>true</enabled><audioCompressionType>G.711ulaw</audioCompressionType></TwoWayAudioChannel>"
        def xml(data):
            return b"<List xmlns='urn:test'>"+data+b"</List>"
        self.assertEqual(parse(xml(channel)),"pcmu")
        self.assertEqual(parse(xml(channel.replace(b"ulaw",b"alaw"))),"pcma")
        for data in (channel*2,channel.replace(b"true",b"false"),channel.replace(b"1",b"2"),b""):
            self.assertFalse(parse(xml(data)))

    def test_camera_tone_detection_requires_alternation(self):
        import ezspeaker as ez
        samples=server.controls.alarm_wave(3)[44:]
        symbols=[ez.tone_symbol(samples[i:i+1600]) for i in range(0,len(samples),1600)]
        self.assertIn("6/6",ez.tone_result([-1]*7+symbols+[0]*3))
        for values in ([1]*80,[2]*80,[0]*80,[-1]*80,[1,2]*40,[1]*10+[2]*8):
            self.assertNotIn("Sequenza rilevata",ez.tone_result(values))

    async def test_isolation_pause_always_clears(self):
        c=self.vision.controls
        cid=self.cid
        c.v.ai=SimpleNamespace(watchers={})
        c.test_allowed=lambda k:True
        c.local_voice=lambda k:("local","MOCK01")
        c.v.states["input_boolean.eac_vision_solo_zone_ai"]={"state":"off"}
        c.v.recorders[cid]=object()
        try:
            probe=asyncio.create_task(c.pause_check(cid))
            await asyncio.sleep(.02)
            self.assertEqual(list(c.v.speaker_pause),[cid])
            with self.assertRaises(web.HTTPConflict):
                await c.pause_check("other")
            probe.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await probe
            self.assertFalse(c.v.speaker_pause)
            self.assertFalse(c.audio_test)
        finally:
            c.v.recorders.pop(cid,None)

    async def test_manual_boot_check_is_bounded_and_stops_when_armed(self):
        import controls, time
        c, cid = self.vision.controls, self.cid
        c.v.ai=SimpleNamespace(watchers={},config={})
        c.test_allowed=lambda k:True
        c.local_voice=lambda k:("local","MOCK01")
        c.v.states["input_boolean.eac_vision_solo_zone_ai"]={"state":"off"}
        c.v.states["script.eac_vision_sirene"]={"state":"off"}
        with patch.object(c,"call") as call, patch.object(controls.ezspeaker,"check_talk") as talk:
            probe=asyncio.create_task(c.pause_check(cid,boot=True))
            await asyncio.sleep(.02)
            self.assertLessEqual(c.v.speaker_pause[cid]-time.monotonic(),79)
            self.assertEqual(list(c.v.speaker_pause),[cid])
            c.v.states["input_boolean.eac_vision_solo_zone_ai"]["state"]="on"
            self.assertIn("annullata",await asyncio.wait_for(probe,2))
            self.assertFalse(c.v.speaker_pause)
            self.assertFalse(c.audio_test)
            call.assert_not_called()
            talk.assert_not_called()
        tick=[0.]
        async def step(s):
            tick[0]+=s
        c.v.states["input_boolean.eac_vision_solo_zone_ai"]["state"]="off"
        with patch.object(controls,"time",SimpleNamespace(monotonic=lambda:tick[0])), \
                patch.object(controls.asyncio,"sleep",side_effect=step), \
                patch.object(c,"call") as call, \
                patch.object(controls.ezspeaker,"check_talk",return_value=(True,"silent")) as talk:
            self.assertIn("silent",await c.pause_check(cid,boot=True))
            self.assertGreaterEqual(tick[0],46)
            talk.assert_called_once()
            call.assert_not_called()
            self.assertFalse(c.v.speaker_pause)
            self.assertFalse(c.audio_test)

    def test_native_speaker_no_replay_after_first_write(self):
        import ezspeaker as ez
        from threading import Event
        from unittest.mock import MagicMock
        client=MagicMock()
        channel=client.open_talk.return_value.__enter__.return_value
        channel.send_audio.side_effect=TimeoutError
        with patch.object(ez,"lan_client",return_value=client):
            outcome,_=ez.transmit("","",[b"frame"],Event(),time.monotonic()+3,retry=True)
        self.assertEqual(outcome,"interrupted")
        channel.send_audio.assert_called_once()
        client.open_talk.assert_called_once()
        client.open_talk.return_value.__exit__.assert_called_once()

    async def test_alarm_sends_once_and_can_stop_all_native_routes(self):
        import ezspeaker as ez
        from unittest.mock import MagicMock
        c=self.vision.controls
        names=["cam"+str(i) for i in range(7)]
        c.local_voice=lambda cid:(cid,"MOCK001")
        c.quick=lambda n: {"siren":"siren."+n}
        c.v.configured=lambda:[(n,{}) for n in names]
        clients={n:MagicMock() for n in names}
        channels=[v.open_talk.return_value.__enter__.return_value for v in clients.values()]
        with patch.object(ez,"alarm_frames",return_value=[b"block"]*937), \
             patch.object(ez,"lan_client",side_effect=lambda n,s:clients[n]), \
             patch.object(c,"_speaker_command") as old:
            for n in names:
                for _ in range(2):
                    c.siren_change("siren."+n,"off","on")
            tasks=[t for _,t in c.tones.values()]
            for _ in range(100):
                if all(t.send_audio.called for t in channels):
                    break
                await asyncio.sleep(.01)
            self.assertTrue(all(t.send_audio.called for t in channels))
            c.stop_tones()
            await asyncio.wait_for(asyncio.gather(*tasks),2)
            self.assertFalse(c.alarm_aac)
            self.assertFalse(c.tones)
            for client in clients.values():
                client.open_talk.assert_called_once()
                client.open_talk.return_value.__exit__.assert_called_once()
            old.assert_not_called()

    async def test_voice_prefers_lan_and_only_falls_back_before_audio(self):
        import ezspeaker as ez
        from unittest.mock import AsyncMock
        c=self.vision.controls
        cid=self.cid
        c.local_voice=lambda k:("local","MOCK00")
        def message():
            return SimpleNamespace(content_type="audio/mp4",
              content=SimpleNamespace(read=AsyncMock(side_effect=[bytes(201),b""])))
        with patch.object(c,"probe_talk",return_value="") as probe, \
             patch.object(ez,"aac_frames",return_value=[b"abc"]), \
             patch.object(ez,"transmit",return_value=("sent","inviato")) as send:
            await c.talk(cid,message())
            probe.assert_not_called()
            self.assertFalse(c.voices)
            send.return_value=("interrupted","interrotto")
            c._talk.clear()
            with self.assertRaises(web.HTTPBadGateway):
                await c.talk(cid,message())
            probe.assert_not_called()
            c._talk.clear()
            send.return_value=("unopened","rifiutato")
            with self.assertRaises(web.HTTPBadGateway):
                await c.talk(cid,message())
            probe.assert_awaited_once()
            self.assertFalse(c.voices)

    async def test_lan_busy_camera_does_not_block_others(self):
        import ezspeaker as ez
        c=self.vision.controls
        c.local_voice=lambda cid:(cid,"MOCK001")
        def deliver(src,*args,**kwargs):
            return ("unopened","occupato") if src=="busy" else ("sent","inviato")
        with patch.object(ez,"alarm_frames",return_value=[b"abc"]), \
             patch.object(ez,"transmit",side_effect=deliver), \
             patch.object(c,"probe_talk",return_value="") as probe:
            self.assertEqual(await asyncio.gather(c.start_tone("busy"),c.start_tone("ok")),[False,True])
            probe.assert_awaited_once_with("busy")
            self.assertIn("occupato",c.tone_status["busy"])
            self.assertIn("inviato",c.tone_status["ok"])

    async def test_unavailable_primary_uses_only_separate_secondary(self):
        c=self.vision.controls
        cid=self.cid
        async def codec(dest):
            return "pcmu" if dest == "speaker_sub_"+cid else ""
        c._speaker_codec = codec
        with patch.object(c, "secondary_speaker", return_value="speaker_sub_"+cid) as alias:
            self.assertEqual(await c.probe_talk(cid),"pcmu")
            alias.assert_awaited_once_with(cid)
            self.assertEqual(c.talk_dest[cid], "speaker_sub_"+cid)
            c._talk_cache.pop(cid)
            self.assertEqual(await c.probe_talk(cid),"pcmu")
            self.assertEqual(c.talk_dest[cid], "speaker_sub_"+cid)
        c.speaker_alts[cid] = ("onvif://other", "onvif://other?subtype=sub")
        self.assertEqual(await c.secondary_speaker(cid),"")

    def test_audio_diagnostics_redact_unknown_replies(self):
        import ezspeaker as ez
        c=self.vision.controls
        self.assertEqual(c._reason("401 unauthorized rtsp://user:pass@camera"),"access")
        self.assertEqual(c._reason("453 Not Enough Bandwidth"),"busy")
        self.assertEqual(c._reason("rtsp://user:pass@camera"),"unavailable")
        self.assertNotIn("secret",ez.talk_error(ValueError("secret")))
        self.assertIn("AAC",ez.talk_error(ValueError("Camera does not report the supported 16 kHz/32 kbps AAC format")))
        with patch.object(ez,"lan_client") as build, patch.object(ez,"quiet_frames",return_value=[b"silent"]*8):
            client=build.return_value
            self.assertTrue(ez.check_talk("","")[0])
            chan=client.open_talk.return_value
            chan.__exit__.assert_called_once()
            self.assertEqual(chan.__enter__.return_value.send_audio.call_count,8)
            chan.__enter__.return_value.receive_audio.assert_not_called()

    def test_isolation_never_gates_another_camera_or_persists(self):
        v=self.vision
        v.speaker_pause[self.cid]=time.monotonic()+2
        with self.assertRaises(web.HTTPServiceUnavailable):
            server.check_video_allowed(v,self.cid)
        server.check_video_allowed(v,"other")
        v.speaker_pause[self.cid]=time.monotonic()-1
        server.check_video_allowed(v,self.cid)
        self.assertNotIn("speaker_pause", v.config)

    def test_isolated_volume_sources(self):
        import ezspeaker as ez
        serial = "EXAMPLE01"
        page = {"deviceInfos":[{"deviceSerial":serial, "supportExt":'{"203": 1}'}],
                "STATUS":{serial:{"optionals":{"CustomVoice_Volume":'{"volume":0,"microphone_volume":30}'}}}}
        self.assertEqual(ez.voice_level(page,serial),0)
        self.assertIsNone(ez.voice_level(page,"OTHERID"))
        page["deviceInfos"][0]["supportExt"]={"203":True}
        self.assertIsNone(ez.voice_level(page,serial))
        row = {"audioType":"talk", "volume":45, "bSupport":True}
        chime = {"audioType":"CH2", "volume":0, "bSupport":True}
        self.assertEqual(ez.talk_level({"data":[row,chime]}),45)
        for rows in ([chime],[row,row],[dict(row,bSupport=False)],[dict(row,volume=True)]):
            self.assertIsNone(ez.talk_level({"data":rows}))

    def test_lan_volume_only_explicit_verified_write(self):
        import ezspeaker as ez
        from unittest.mock import MagicMock
        for url in ["onvif://u:p@127.0.0.1","onvif://u:p@8.8.8.8","onvif://u:p@169.254.1.1",
                    "rtsp://u:p@192.168.1.1","onvif://192.168.1.1"]:
            self.assertIsNone(ez.lan_client(url, "EXAMPLE01"))
        client=MagicMock()
        record=lambda n: SimpleNamespace(volume=n,raw=bytes([0,68,0,0,n])+bytes(63))
        client.audioout_volume.return_value=record(0)
        client.set_audio_output_volume.return_value=record(100)
        with patch.object(ez,"lan_client",return_value=client):
            for change in (None,(5,100),(0,101),(0,True)):
                self.assertEqual(ez.inspect_level("","",change=change),{"level":0,"writable":True})
            client.set_audio_output_volume.assert_not_called()
            self.assertTrue(ez.inspect_level("","",change=(0,100))["confirmed"])
            client.set_audio_output_volume.assert_called_once_with(100)
            client.audioout_volume.side_effect=ValueError("private")
            self.assertEqual(ez.inspect_level("",""),{"state":"unknown"})

    async def test_ui_never_reopens_working_speaker(self):
        c=self.vision.controls
        cid=self.cid
        c._talk_cache[cid]=(0,"pcmu")
        c.extra_probe[cid]=(0,"pcmu")
        with patch.object(c,"_speaker_codec",return_value="pcma") as probe:
            await c.passive_talk(cid)
            probe.assert_not_called()
            c.reset_speaker(cid)
            self.assertNotIn(cid,c.extra_probe)
            self.assertEqual(await c.probe_talk(cid),"pcma")
            probe.assert_awaited_once()

    async def test_native_test_guard_and_stop_on_failure(self):
        c=self.vision.controls
        cid=self.cid
        c.quick=lambda x: {"siren":"siren.front"}
        c.v.states={"siren.front":{"state":"off"},"script.eac_vision_sirene":{"state":"off"},
                    "input_boolean.eac_vision_solo_zone_ai":{"state":"on"}}
        with self.assertRaises(web.HTTPConflict):
            await c.isolated_test(cid,"native")
        c.v.states["input_boolean.eac_vision_solo_zone_ai"]["state"]="off"
        calls=[]
        async def send(kind, action, data):
            calls.append((kind,action,data["entity_id"]))
            if action=="turn_on":
                c.siren_change("siren.front","off","on")
                raise TimeoutError
        c.call=send
        self.assertFalse((await c.isolated_test(cid,"native"))[0])
        self.assertEqual(calls,[("siren","turn_on","siren.front"),("siren","turn_off","siren.front")])
        self.assertFalse(c.audio_test)
        self.assertFalse(c.tones)

    async def test_native_test_single_camera_and_disconnect(self):
        c=self.vision.controls
        c.quick=lambda x: {"siren":"siren.front"}
        c.v.states={k:{"state":"off"} for k in ("siren.front","script.eac_vision_sirene",
                                              "input_boolean.eac_vision_solo_zone_ai")}
        calls=[]
        async def send(domain,service,data):
            calls.append(service)
            if service=="turn_on":
                c.siren_change("siren.front","off","on")
                self.assertFalse(c.tones)
                self.assertFalse(c.test_allowed(self.cid))
        c.call=send
        task=asyncio.create_task(c.isolated_test(self.cid,"native"))
        await asyncio.sleep(.03)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(calls,["turn_on","turn_off"])
        self.assertFalse(c.audio_test)
        self.assertFalse(c.tones)
        self.assertEqual((await self.ingress.post("/api/cam/speaker-lan?cam="+self.cid)).status,403)
        self.assertEqual((await self.lan.post("/eacnvr/speaker-lan?key="+self.vision.client_key)).status,405)

    async def test_speaker_refusal_and_timeout_never_replay(self):
        c = self.vision.controls
        cid = self.cid
        dest = "speaker_" + cid
        c.talk_dest[cid] = dest
        for error in (server.controls.SpeakerRejected("busy"), TimeoutError()):
            sends = []
            async def send(target, src):
                sends.append((target, bool(src)))
                if src:
                    raise error
            c._speaker_command = send
            c._talk_cache[cid] = (time.monotonic(), "pcma")
            self.assertFalse(await c.start_tone(cid, 3))
            self.assertEqual(sends, [(dest, True), (dest, False)])

    async def test_packet_confirmation_requires_outgoing_audio(self):
        c = self.vision.controls
        cid = self.cid
        c.talk_dest[cid] = "speaker_" + cid
        c._talk_cache[cid] = (time.monotonic(), "pcmu")
        sends = []
        async def send(target, src):
            sends.append(bool(src))
        c._speaker_command = send
        async def none(_):
            return 0
        c._speaker_packets = none
        self.assertFalse(await c.start_tone(cid, 3))
        self.assertIn("nessun invio", c.tone_status[cid])
        async def sent(_):
            c.stop_tones(cid)
            return 34
        c._speaker_packets = sent
        self.assertNotIn(cid,c.extra_probe)
        self.assertNotIn(cid,c._talk_cache)
        with patch.object(c, "_speaker_codec",return_value="pcmu") as refresh:
            self.assertTrue(await c.start_tone(cid, 3))
            refresh.assert_awaited_once_with("speaker_" + cid)
        self.assertIn("34 pacchetti", c.tone_status[cid])
        self.assertEqual(sends,[True,False,True,False])

    async def test_speaker_check_no_audio_and_no_raw_cloud_fields(self):
        c = self.vision.controls
        body = {"meta":{"status":1},"channelWhistleList":[{"channel":2,"volume":100},
                {"channel":1,"deviceSerial":"secret","volume":"0","duration":60,"extra":"private"}]}
        filtered = server.controls.whistle_fields(body)
        self.assertEqual(filtered,{"volume":0,"duration":60})
        self.assertFalse(server.controls.whistle_fields({"volume":"private"}))
        async def info(_):
            return filtered
        c.whistle_info = info
        c.extra_probe[self.cid] = (time.monotonic(), "pcmu")
        c._talk_cache[self.cid] = (time.monotonic(), "pcmu")
        c.talk_dest[self.cid] = "speaker_" + self.cid
        url = "/api/cam/speaker-check?cam=" + self.cid
        self.assertEqual((await self.ingress.post(url)).status,403)
        with patch.object(server.controls,"read_output_level",return_value={"level": 1}):
            result = await self.ingress.post(url,headers={"X-EAC-Control":"speaker-check"})
        self.assertEqual(await result.json(), {"codec":"pcmu","separate":True,"alarm":filtered,"cloud":{},"output":{"level":1}})
        self.assertFalse(c.tones)
        self.assertFalse(c._talk)

    async def test_read_local_level_only_from_own_onvif_service(self):
        c = server.controls
        from unittest.mock import MagicMock
        result = b"""<Envelope xmlns="urn:soap"><GetAudioOutputConfigurationsResponse>
        <Configurations token="redacted"><OutputLevel>0</OutputLevel>
        <SendPrimacy>http://www.onvif.org/ver20/HalfDuplex/Client</SendPrimacy>
        </Configurations></GetAudioOutputConfigurationsResponse></Envelope>"""
        calls = []
        destination = "http://192.168.1.50:80/onvif/Media"
        def post(url, data, **kwargs):
            self.assertFalse(kwargs["allow_redirects"])
            self.assertNotIn("password", url)
            self.assertNotIn("SetAudio", data.decode())
            calls.append(url)
            async def chunks(n):
                if b"GetCapabilities" in data:
                    yield ("<Envelope><Media><XAddr>"+destination+"</XAddr></Media></Envelope>").encode()
                elif b"GetAudioOutputConfigurationOptions" in data:
                    yield b"<Envelope><Fault/></Envelope>"
                else:
                    self.assertIn(b"GetAudioOutputConfigurations",data)
                    yield result
            ret = MagicMock()
            ret.__aenter__.return_value = SimpleNamespace(status=200,content=SimpleNamespace(iter_chunked=chunks))
            return ret
        with patch.object(aiohttp.ClientSession,"post",side_effect=post):
            src="onvif://user:password@192.168.1.50:80?subtype=main"
            self.assertEqual(await c.read_output_level(src),{"level":0,"direction":"Client"})
            self.assertEqual(len(calls),4)
            destination="http://192.168.1.51:80/onvif/Media"
            self.assertEqual(await c.read_output_level(src),{})
            self.assertEqual(len(calls),5)
            for url in ("rtsp://user:pass@192.168.1.50","onvif://user:pass@127.0.0.1",
                        "onvif://user:pass@example.org","onvif://user:pass@8.8.8.8"):
                self.assertEqual(await c.read_output_level(url),{})
            self.assertEqual(len(calls),5)

    async def test_level_range_readback_and_no_write_on_stale_input(self):
        c = server.controls
        from unittest.mock import MagicMock
        writes = []
        level = 0
        def post(url, data, **kwargs):
            async def chunks(n):
                nonlocal level
                if b"GetCapabilities" in data:
                    yield b"<Envelope><Media><XAddr>http://192.168.1.50/onvif/Media</XAddr></Media></Envelope>"
                elif b"GetAudioOutputConfigurationOptions" in data:
                    yield b"<Envelope><OutputLevelRange><Min>0</Min><Max>100</Max></OutputLevelRange></Envelope>"
                elif b"SetAudioOutputConfiguration" in data:
                    root = c.ET.fromstring(data)
                    cfg = root.find(".//{*}Configuration")
                    self.assertEqual(cfg.get("token"),"one")
                    self.assertEqual(cfg.findtext("{*}OutputToken"),"port1")
                    self.assertEqual(cfg.findtext("{*}SendPrimacy"),"Auto")
                    writes.append(int(cfg.findtext("{*}OutputLevel")))
                    if len(writes)==2:
                        level = writes[-1]
                    yield b"<Envelope><SetAudioOutputConfigurationResponse/></Envelope>"
                else:
                    yield (f'<Envelope><GetAudioOutputConfigurationsResponse><Configurations token="one">'
                           '<OutputToken>port1</OutputToken><SendPrimacy>Auto</SendPrimacy>'
                           f'<OutputLevel>{level}</OutputLevel></Configurations>'
                           '</GetAudioOutputConfigurationsResponse></Envelope>').encode()
            ret = MagicMock()
            ret.__aenter__.return_value = SimpleNamespace(status=200,content=SimpleNamespace(iter_chunked=chunks))
            return ret
        with patch.object(aiohttp.ClientSession,"post",side_effect=post):
            read = c.read_output_level
            src="onvif://user:password@192.168.1.50:80"
            self.assertEqual((await read(src))["max"],100)
            for change in [(1,50),(0,110),(0,-1),(0,0)]:
                self.assertFalse((await read(src,change=change)).get("confirmed"))
            self.assertFalse(writes)
            self.assertFalse((await read(src,change=(0,60)))["confirmed"])
            self.assertEqual(writes,[60])
            self.assertTrue((await read(src,change=(0,50)))["confirmed"])
            self.assertEqual(writes,[60,50])
        endpoint="/api/cam/speaker-level?cam="+self.cid
        self.assertEqual((await self.ingress.post(endpoint)).status,403)
        headers={"X-EAC-Control":"speaker-level"}
        self.assertEqual((await self.ingress.post(endpoint,headers=headers)).status,400)
        with patch.object(c,"read_output_level",return_value={"confirmed":True,"level":60}) as check:
            res=await self.ingress.post(endpoint+"&previous=0&level=60",headers=headers)
            self.assertEqual(await res.json(),{"level":60})
            check.assert_awaited_once_with(self.vision.sources[self.cid],change=(0,60))

    async def test_speaker_probe_never_sends_audio_and_is_cached(self):
        c = self.vision.controls
        cid = self.cid
        checked = []
        async def probe(dest):
            checked.append(dest)
            return "pcma" if dest.startswith("speaker_") else ""
        c._speaker_codec = probe
        for _ in range(3):
            c._talk_cache.clear()
            self.assertEqual(await c.probe_talk(cid), "pcma")
            self.assertEqual(c.talk_dest[cid], "speaker_"+cid)
        self.assertEqual(checked.count("speaker_"+cid), 1)
        self.assertFalse(c.tones)

    async def test_return_audio_secondary_profile_and_no_talk(self):
        c = self.vision.controls
        self.vision.sources[self.cid] = "rtsp://example.invalid"
        self.vision.ai = SimpleNamespace(low_streams={self.cid:"ai_" + self.cid})
        async def check(src):
            return "pcma" if src.startswith("ai_") else ""
        c._speaker_codec = check
        self.assertEqual(await c.probe_talk(self.cid), "pcma")
        self.assertEqual(c.talk_dest[self.cid], "ai_" + self.cid)
        self.assertFalse(await c.start_tone("no_backchannel"))
        self.assertFalse(c.tones)
        self.assertIn("non disponibile", c.tone_status["no_backchannel"])

    async def test_speaker_test_ingress_only_has_fixed_duration(self):
        c = self.vision.controls
        endpoint = "/api/cam/speaker-test?cam=" + self.cid
        self.assertEqual((await self.ingress.post(endpoint)).status,403)
        self.assertEqual((await self.ingress.get(endpoint)).status,405)
        # The LAN wildcard OPTIONS route makes aiohttp reject POST with 405.
        self.assertEqual((await self.lan.post("/eacnvr/speaker-test?key="+self.vision.client_key)).status,405)
        calls = []
        def fake(cid, seconds):
            calls.append((cid,seconds))
            return asyncio.create_task(asyncio.sleep(0, result=True))
        c.start_tone = fake
        headers = {"X-EAC-Control":"speaker-test"}
        self.assertEqual((await self.ingress.post(endpoint + "&seconds=60",headers=headers)).status,200)
        self.assertEqual(calls,[(self.cid,3)])

    async def test_global_sirens_explicit_authenticated_post(self):
        calls = []
        async def service(*args):
            calls.append(args)
        self.vision.controls.call = service
        script = "script.eac_vision_sirene"
        path = "/eacnvr/sirens?key=" + self.vision.client_key
        self.assertEqual((await self.lan.post("/eacnvr/sirens?on=1")).status, 403)
        self.assertEqual((await self.lan.get(path + "&on=1")).status, 405)
        for arg in ("", "&on=1&on=0", "&on=true", "&on=2"):
            self.assertEqual((await self.lan.post(path + arg)).status, 400)
        self.assertEqual((await self.lan.post(path + "&on=1")).status, 409)
        self.assertEqual((await self.ingress.post("/api/cam/sirens?on=1")).status, 403)
        self.assertFalse(calls)
        self.vision.states[script] = {"state":"off"}
        self.assertEqual((await self.lan.post(path + "&on=1")).status, 200)
        self.vision.states[script] = {"state":"on"}
        self.assertEqual((await self.lan.post(path + "&on=1")).status, 409)
        self.assertEqual((await self.ingress.post("/api/cam/sirens?on=0", headers={"X-EAC-Control":"sirens"})).status, 200)
        self.vision.states.pop(script)
        self.assertEqual((await self.lan.post(path + "&on=0")).status, 200)
        self.assertEqual(calls, [("script","turn_on",{"entity_id":script,"variables":{"comando":cmd}})
                                 for cmd in ("avvia","ferma","ferma")])

    async def test_live_audio_is_on_demand_and_shares_recorder_source(self):
        cid = self.cid
        low = "ai_" + cid
        v = self.vision
        v.ai = SimpleNamespace(low_streams={cid:low})
        req = SimpleNamespace(app={server.VISION_KEY:v}, query={})
        self.assertEqual(server.listening_stream(req, cid, low), low)
        req.query["audio"] = "1"
        config = v.relay_config()
        self.assertIn("listen_" + cid + "_" + cid + ":", config)
        self.assertIn("?audio#audio=aac", config)
        self.assertNotIn("#video=", config)
        self.assertEqual(server.listening_stream(req,cid,low), "listen_" + low + "_" + cid)
        v.recorder_audio_source[cid] = low
        self.assertEqual(server.listening_stream(req,cid,cid), "listen_" + cid + "_" + low)

    async def test_hls_supports_ios_mp4_and_ts_fallback(self):
        class FakeResponse:
            status = 200
            headers = {"Content-Type": "application/vnd.apple.mpegurl"}
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_):
                return False
            async def read(self):
                return b"#EXTM3U\n"
        class FakeSession:
            def __init__(self):
                self.urls = []
            def get(self, url):
                self.urls.append(url)
                return FakeResponse()
        fake = FakeSession()
        self.vision.session = fake
        self.vision.relay = SimpleNamespace(returncode=None)
        endpoint = f"/eacnvr/hls.m3u8?src={self.cid}&key={self.vision.client_key}"
        self.assertEqual((await self.lan.get(endpoint)).status, 200)
        self.assertTrue(fake.urls[-1].endswith("&mp4"))
        self.assertEqual((await self.lan.get(endpoint + "&audio=1")).status, 200)
        self.assertIn("src=listen_" + self.cid + "_" + self.cid + "&mp4", fake.urls[-1])
        self.assertEqual((await self.lan.get(endpoint + "&mode=ts")).status, 200)
        self.assertTrue(fake.urls[-1].endswith("src=" + self.cid))
        self.assertEqual((await self.lan.get(endpoint + "&mode=invalid")).status, 400)
        with patch.object(server, "ai_of", return_value=SimpleNamespace(low_streams={})):
            self.assertEqual((await self.lan.get(endpoint + "&quality=sub")).status, 404)
        with patch.object(server, "ai_of", return_value=SimpleNamespace(low_streams={self.cid: "ai_" + self.cid})):
            self.assertEqual((await self.lan.get(endpoint + "&quality=sub")).status, 200)
            self.assertTrue(fake.urls[-1].endswith("src=ai_" + self.cid + "&mp4"))

    async def test_hls_segment_recovers_from_transient_relay_error(self):
        class FakeResponse:
            headers = {"Content-Type": "video/iso.segment"}
            def __init__(self, status):
                self.status = status
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_):
                return False
            async def read(self):
                return b"segment-data"
        class FakeSession:
            def __init__(self):
                self.calls = 0
            def get(self, _url):
                self.calls += 1
                return FakeResponse(502 if self.calls == 1 else 200)
        fake = FakeSession()
        self.vision.session = fake
        self.vision.relay = SimpleNamespace(returncode=None)
        response = await self.lan.get("/eacnvr/hls/segment.m4s?id=ABCDEFGH&n=0&key=" + self.vision.client_key)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), b"segment-data")
        self.assertEqual(fake.calls, 2)

    async def test_cleanup_removes_expired_recording(self):
        self.vision.set_storage(str(core.MEDIA / "nas"), 3, 0)
        folder = core.MEDIA / "nas" / self.cid
        folder.mkdir()
        old = folder / "2026-11-19_12-00-00.mp4"
        new = folder / "2026-11-24_12-00-00.mp4"
        old.write_bytes(b"old")
        new.write_bytes(b"new")
        os.utime(old, (time.time() - 4 * 86400, time.time() - 4 * 86400))
        # Isolate age retention from the separate 5% free-space policy.
        with patch.object(core.shutil, "disk_usage", return_value=SimpleNamespace(total=100 * 1024**3, free=50 * 1024**3)):
            self.vision.cleanup_recordings()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    async def test_protected_day_survives_retention_and_low_space(self):
        self.vision.set_storage(str(core.MEDIA / "nas"), 3, 0)
        folder = core.MEDIA / "nas" / self.cid
        folder.mkdir()
        pinned = folder / "2026-12-04_12-00-00.mp4"
        disposable = folder / "2026-12-03_12-00-00.mp4"
        pinned.write_bytes(b"keep")
        disposable.write_bytes(b"delete")
        old = time.time() - 5 * 86400
        os.utime(pinned, (old, old))
        os.utime(disposable, (old, old))
        response = await self.ingress.post("/api/recordings/protection",
                                           json={"cam": self.cid, "day": "2026-12-04", "protected": True})
        self.assertEqual(response.status, 200)
        self.assertEqual((await (await self.ingress.get("/api/status")).json())["protected_recordings"][self.cid],
                         ["2026-12-04"])
        with patch.object(core.shutil, "disk_usage", return_value=SimpleNamespace(total=100 * 1024**3,
                                                                                    free=1 * 1024**3)):
            self.vision.cleanup_recordings()
        self.assertTrue(pinned.exists())
        self.assertFalse(disposable.exists())
        await self.ingress.post("/api/recordings/protection",
                                json={"cam": self.cid, "day": "2026-12-04", "protected": False})
        self.vision.cleanup_recordings()
        self.assertFalse(pinned.exists())

    async def test_noise_index_is_available_to_web_and_iphone(self):
        self.vision.set_storage(str(core.MEDIA / "nas"), 3, 0)
        folder = core.MEDIA / "nas" / self.cid
        folder.mkdir()
        name = "2026-11-25_12-00-00.mp4"
        (folder / name).write_bytes(b"completed")
        self.vision.noise.day(self.cid, "2026-11-25")
        self.vision.noise.db.execute("INSERT INTO levels(cam,name,peak) VALUES(?,?,?)", (self.cid, name, -19.5))
        self.vision.noise.db.commit()
        local = await self.ingress.get(f"/api/noise/{self.cid}?day=2026-11-25")
        remote = await self.lan.get(f"/eacnvr/noise?cam={self.cid}&day=2026-11-25&key={self.vision.client_key}")
        self.assertEqual(local.status, 200)
        self.assertEqual(remote.status, 200)
        self.assertEqual((await local.json())[0]["peak_db"], -19.5)
        self.assertEqual(await remote.json(), await local.json())
        self.assertEqual((await self.ingress.get(f"/api/noise/{self.cid}?day=wrong")).status, 400)

    async def test_preview_live_reuses_frame_with_authentication_and_expiry(self):
        ai_service = self.vision.ai = ai.VisionAI(self.vision)
        url = "/eacnvr/preview.jpg?cam=" + self.cid
        self.assertEqual((await self.lan.get(url)).status, 403)
        url += "&key=" + self.vision.client_key
        self.assertEqual((await self.lan.get(url)).status, 503)
        self.assertEqual((await self.ingress.get("/api/preview/unknown")).status, 404)
        pixels = np.zeros((360, 640, 3), np.uint8)
        ai_service.preview_frames[self.cid] = (time.monotonic(), pixels)
        with patch.object(ai.cv2, "imencode", wraps=ai.cv2.imencode) as encode:
            responses = await asyncio.gather(self.lan.get(url),
                self.ingress.get("/api/preview/" + self.cid),
                self.ingress.get("/api/snapshot/" + self.cid + "?quick=1"))
            self.assertEqual(encode.call_count, 1)
            for r in responses:
                self.assertEqual(r.status, 200)
                self.assertIn("no-store", r.headers["Cache-Control"])
                self.assertEqual(r.content_type, "image/jpeg")
            frames = [await r.read() for r in responses]
            self.assertEqual(len(set(frames)), 1)
            self.assertEqual(ai.cv2.imdecode(np.frombuffer(frames[0], np.uint8), 1).shape, pixels.shape)
            ai_service.preview_frames[self.cid] = (time.monotonic(), pixels + 127)
            self.assertNotEqual(await (await self.lan.get(url)).read(), frames[0])
            ai_service.preview_frames[self.cid] = (time.monotonic() - 3, pixels)
            self.assertEqual((await self.lan.get(url)).status, 503)
            self.assertEqual(encode.call_count, 2)

    async def test_preview_seven_cameras_no_cross_talk(self):
        service = self.vision.ai = ai.VisionAI(self.vision)
        for i in range(7):
            cid = str(i)
            service.preview_frames[cid] = (time.monotonic(), np.full((360,640,3), i*30, np.uint8))
        frames = await asyncio.gather(*(service.preview_jpeg(str(i)) for i in range(7)))
        for i, data in enumerate(frames):
            decoded = ai.cv2.imdecode(np.frombuffer(data, np.uint8), 1)
            self.assertAlmostEqual(float(decoded.mean()), i * 30, delta=1)

    async def test_ai_config_events_and_snapshot(self):
        self.vision.ai = ai.VisionAI(self.vision)
        self.assertEqual(self.vision.ai.config["max_cameras"], 16)
        result = await self.ingress.post("/api/ai/config", json={"cam": self.cid, "persona": False, "sensitivity": 2})
        self.assertEqual(result.status, 200)
        self.assertFalse((await result.json())["cams"][self.cid]["labels"]["persona"])
        event = self.vision.ai.publish(self.cid, "veicolo", {"score": .89, "box": [.1, .2, .3, .4]},
                                       np.zeros((360, 640, 3), dtype=np.uint8), int(time.time() * 1000))
        listed = await (await self.ingress.get("/api/ai/events?label=veicolo")).json()
        self.assertEqual(listed[0]["id"], event["id"])
        image = await self.ingress.get("/api/ai/event/" + event["id"] + ".jpg")
        self.assertEqual(image.status, 200)
        self.assertTrue((await image.read()).startswith(b"\xff\xd8"))
        remote = await (await self.lan.get("/eacnvr/state?key=" + self.vision.client_key)).json()
        self.assertIn(self.cid, remote["cams"])

    async def test_zone_geometry_only_from_server(self):
        self.vision.ai = ai.VisionAI(self.vision)
        url = "/eacnvr/ai/config?key=" + self.vision.client_key
        body = {"cam": self.cid, "zone": [.1, .2, .8, .9]}
        self.assertEqual((await self.lan.post(url, json=body)).status, 403)
        self.assertEqual((await self.ingress.post("/api/ai/config", json=body)).status, 200)
        for bad in ({"cam": self.cid, "zone_enabled": True}, {"zones_only": 1}, {"zones_only": True, "cam": self.cid}):
            self.assertEqual((await self.lan.post(url, json=bad)).status, 400)
        for value in (True, False):
            result = await self.lan.post(url, json={"zones_only": value})
            self.assertEqual((await result.json())["zones_only"], value)
            self.assertEqual(ai.VisionAI(self.vision).config["zones_only"], value)
            self.assertEqual((await self.lan.post(url, json=dict(body, zone=None))).status, 403)

    async def test_polygon_zone_and_legacy_viewers(self):
        detector = self.vision.ai = ai.VisionAI(self.vision)
        poly = [[.1,.1],[.9,.1],[.9,.4],[.4,.4],[.4,.9],[.1,.9]]
        state = detector.set({"cam": self.cid, "zone": poly})["cams"][self.cid]
        self.assertEqual(state["zone"], [.1,.1,.9,.9])
        self.assertEqual(state["zone_points"], poly)
        self.assertEqual(ai.VisionAI(self.vision).cam_config(self.cid)["zone"], poly)
        self.assertTrue(ai.in_zone(poly, {"box": [.1,.1,.2,.6]}))
        self.assertFalse(ai.in_zone(poly, {"box": [.6,.1,.2,.6]}))
        self.assertTrue(ai.in_zone(poly, {"box": [.3,.1,.2,.6]}))
        for bad in ([[0,0],[1,1],[0,1],[1,0]], [[0,0],[1,1],[.5,.5]],
                    [[0,0],[1,0],[1,0]], [[0,0],[1,0],[1,2]]):
            with self.assertRaises(ValueError):
                detector.set({"cam":self.cid,"zone":bad})
        self.assertEqual(detector.cam_config(self.cid)["zone"], poly)

    async def test_ha_sensors_filtered_like_events(self):
        detector = self.vision.ai = ai.VisionAI(self.vision)
        detector.set({"cam":self.cid, "zone":[[0,0],[1,0],[0,1]]})
        detector.set_zones(True)
        now = int(time.time()*1000)
        rt = detector.runtime[self.cid] = dict(tracks={}, watching=True, last_infer=now,
                                                counts=dict.fromkeys(ai.LABELS,0))
        frame = np.zeros((360,640,3), dtype=np.uint8)
        mask = np.ones((90,160), dtype=bool)
        def detect(x):
            detector.follow(self.cid, frame, mask, now, [dict(label="persona", score=.91, box=[x,.05,.2,.6])])
        def states():
            return {v["attributes"]["tipo"]:v["state"] for k,v in detector.sensor_states()
                    if v["attributes"]["camera_id"] == self.cid}
        detect(.7)
        self.assertEqual(set(states().values()), {"off"})
        self.assertFalse(detector.events())
        detect(.1)
        self.assertEqual(states(),dict(persona="on",rilevamento="on",veicolo="off",animale="off"))
        rt["tracks"]["persona"]["last"] -= 9000
        self.assertEqual(set(states().values()), {"off"})
        detector.set_zones(False)
        detect(.7)
        self.assertEqual(states()["persona"], "on")
        detector.set_zones(True)
        self.assertEqual(set(states().values()), {"off"})
        rt["watching"] = False
        self.assertEqual(set(states().values()), {"unavailable"})

    async def test_ha_sensor_delivery(self):
        sent = {}
        async def receive(request):
            sent[request.path] = await request.json()
            return web.json_response({},status=201)
        app = web.Application()
        app.router.add_post("/api/{path:.*}",receive)
        fake = TestServer(app)
        await fake.start_server()
        detector = self.vision.ai = ai.VisionAI(self.vision)
        self.vision.token = "test"
        try:
            async with aiohttp.ClientSession() as session:
                self.vision.session = session
                with patch.object(core,"HA_REST",str(fake.make_url("/api")).rstrip("/")):
                    detector.runtime[self.cid] = dict(tracks={},watching=True,last_infer=int(time.time()*1000))
                    await detector.write_sensors()
                    key = "/api/states/binary_sensor.eac_vision_" + self.cid + "_persona"
                    self.assertEqual(sent[key]["state"],"off")
                    sent.clear()
                    await detector.write_sensors()
                    self.assertFalse(sent)
                    await detector.write_sensors(stopping=True)
                    self.assertEqual(sent[key]["state"],"unavailable")
        finally:
            self.vision.session = None
            await fake.close()

    async def test_ai_zone_config(self):
        detector = self.vision.ai = ai.VisionAI(self.vision)
        for bad in ([0, 0, 1], [0, 0, 2, 1], [0, 1, 1, .2], [False, 0, 1, 1]):
            with self.assertRaises(ValueError):
                detector.set(dict(cam=self.cid, zone=bad))
        zone = [.1, .6, .5, .95]
        detector.set(dict(cam=self.cid, zone=zone))
        self.assertFalse(detector.state()["zones_only"])
        detector.set_zones(True, from_ha=True)
        self.assertFalse(detector.zone_pending)
        self.assertTrue(detector.state()["zones_only"])
        for cid in (self.cid, "other"):
            detector.runtime[cid] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
            list(detector._tracking(cid, None, np.ones((90,160),bool), 10000,
                                    [dict(label="persona", score=.65, box=[.7,.1,.1,.5])]))
        self.assertEqual(detector.runtime[self.cid]["counts"]["persona"], 0)
        self.assertEqual(detector.runtime["other"]["counts"]["persona"], 1)
        detector.set_zones(False)
        self.assertTrue(detector.zone_pending)
        self.assertEqual(ai.VisionAI(self.vision).cam_config(self.cid)["zone"], zone)

    async def test_ai_zone_events(self):
        detector = self.vision.ai = ai.VisionAI(self.vision)
        runtime = detector.runtime[self.cid] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
        detector.set(dict(cam=self.cid, zone=[.1, .6, .5, .95]))
        detector.set_zones(True)
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        outside = [{"label": label, "score": .99, "box": [.4, .1, .4, .7]} for label in ai.LABELS]
        for offset in (0, 400):
            detector.follow(self.cid, frame, mask, at + offset, outside)
        self.assertFalse(runtime["tracks"])
        self.assertFalse(detector.events())
        inside = {"label": "persona", "score": .88, "box": [.2, .1, .3, .7]}
        detector.follow(self.cid, frame, mask, at + 800, outside + [inside])
        self.assertEqual(detector.events()[0]["box"], inside["box"])
        detector.set_zones(False)
        self.assertTrue(detector.events()[0]["end"])
        self.assertFalse(runtime["tracks"])
        detector.follow(self.cid, frame, mask, at + 1200, outside[:1])
        self.assertEqual(len(detector.events()), 2)

    async def test_zone_person_near_rail_needs_two_inside_samples(self):
        detector = self.fresh_detector()
        detector.set(dict(cam=self.cid, zone=[[.1,.1],[.3,.1],[.5,.9],[.1,.9]]))
        detector.set_zones(True)
        frame = np.zeros((360,640,3), np.uint8)
        mask = np.ones((90,160), dtype=bool)
        at = int(time.time()*1000)
        # At y=.7 the sloping boundary is x=.45.
        edge = dict(label="persona", score=.94, box=[.395,.1,.1,.6])
        outside = dict(edge, box=[.41,.1,.1,.6])
        for i, det in enumerate([outside, edge, outside]):
            detector.follow(self.cid, frame, mask, at+i*500, [det])
        self.assertFalse(detector.events())
        self.assertFalse(detector.alert_page(0,100))
        detector.follow(self.cid, frame, mask, at+8000, [edge])
        self.assertFalse(detector.events())
        detector.follow(self.cid, frame, mask, at+9000, [edge])
        self.assertEqual(len(detector.alert_page(0,100)), 1)

    async def test_zone_filter_precedes_tracking_and_verification(self):
        detector = self.vision.ai = ai.VisionAI(self.vision)
        rt = detector.runtime[self.cid] = dict(tracks={}, counts=dict.fromkeys(ai.LABELS,0))
        detector.set(dict(cam=self.cid, zone=[0,0,.5,1]))
        detector.set_zones(True)
        frame = np.zeros((360,640,3), dtype=np.uint8)
        mask = np.ones((90,160), dtype=bool)
        at = int(time.time()*1000)
        outside = [dict(label=label,score=.99,box=[.7,.1,.2,.6]) for label in ai.LABELS]
        with patch.object(detector, "second_look", side_effect=AssertionError("outside")) as verify:
            for n in range(5):
                detector.follow(self.cid, frame, mask, at+n*250, outside)
            verify.assert_not_called()
        self.assertFalse(rt["tracks"])
        self.assertFalse(detector.events())
        self.assertFalse(detector.alert_page(0,100))
        inside = dict(label="persona",score=.90,box=[.1,.1,.2,.6])
        detector.follow(self.cid, frame, mask, at+1500, outside+[inside])
        self.assertEqual(len(detector.alert_page(0,100)),1)
        detector.set_zones(False)
        detector.follow(self.cid, frame, mask, at+2000, [dict(inside,box=[.7,.1,.2,.6])])
        self.assertEqual(len(detector.events()),2)
        self.assertEqual(len(detector.events(zones=True)),1)
        day = datetime.fromtimestamp(at/1000).strftime("%Y-%m-%d")
        for client, url in [(self.ingress,"/api/ai/events?limit=60"), (self.lan,"/eacnvr/events?key="+self.vision.client_key)]:
            for suffix in ("", "&day="+day):
                rows = await (await client.get(url+suffix+"&scope=zones")).json()
                self.assertEqual(len(rows),1)
                self.assertEqual(rows[0]["box"],inside["box"])

    async def test_ai_zone_verification(self):
        detector = self.vision.ai = ai.VisionAI(self.vision)
        detector.runtime[self.cid] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
        detector.set(dict(cam=self.cid, zone=[.1, .1, .5, .95]))
        detector.set_zones(True)
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        inside = {"label": "veicolo", "score": .95, "box": [.2, .1, .3, .7]}
        at = int(time.time() * 1000)
        for i in range(4):
            steps = detector._tracking(self.cid, frame, mask, at + 400*i, [inside])
            if i % 2 == 0:
                self.assertIsNone(next(steps, None))
                continue
            self.assertEqual(next(steps), inside)
            if i == 3:
                detector.set(dict(cam=self.cid, zone=[.6, .1, .9, .95]))
            with self.assertRaises(StopIteration):
                steps.send(dict(inside, box=[.7, .1, .2, .7], label="persona"))
        self.assertFalse(detector.events())

    async def test_ai_person_crossing_creates_event_on_two_close_frames(self):
        self.vision.ai = ai.VisionAI(self.vision)
        detector = self.vision.ai
        detector.runtime[self.cid] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        motion = np.ones((90, 160), dtype=bool)
        person = [{"label": "persona", "score": .88, "box": [.2, .1, .3, .7]}]
        at = int(time.time() * 1000)
        # persona evidente che si muove: evento gia' alla prima analisi, la seconda non ne crea un altro
        detector.follow(self.cid, frame, motion, at, person)
        self.assertEqual(len(detector.events()), 1)
        detector.follow(self.cid, frame, motion, at + 400, person)
        self.assertEqual(len(detector.events()), 1)
        self.assertEqual(detector.events()[0]["label"], "persona")

    async def test_ai_keeps_slow_person_and_persists_event_immediately(self):
        self.vision.ai = ai.VisionAI(self.vision)
        detector = self.vision.ai
        detector.runtime[self.cid] = {"motion": True, "counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}, "last_infer": 0}
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        sparse_motion = np.zeros((90, 160), dtype=bool)
        person = [{"label": "persona", "score": .62, "box": [.2, .1, .3, .7]}]
        at = int(time.time() * 1000)
        detector.follow(self.cid, frame, sparse_motion, at, person)
        self.assertEqual(detector.events(), [])
        with patch.object(ai.time, "time", return_value=(at + 4200) / 1000):
            detector.expire()
        detector.follow(self.cid, frame, sparse_motion, at + 4500, person)
        self.assertEqual(len(detector.events()), 1)
        event_id = detector.events()[0]["id"]
        self.assertEqual(ai.VisionAI(self.vision).events()[0]["id"], event_id)
        with patch.object(ai.time, "time", return_value=(at + 14000) / 1000):
            detector.expire()
        saved = ai.VisionAI(self.vision).events()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["id"], event_id)
        self.assertGreater(saved[0]["end"], 0)

    async def test_companion_push_settings_and_delivery(self):
        sent = []
        async def services(_request):
            return web.json_response([{"domain": "notify", "services": {"mobile_app_iphone": {}, "other": {}}}])
        async def notify(request):
            sent.append(await request.json())
            return web.json_response([])
        fake_app = web.Application()
        fake_app.router.add_get("/api/services", services)
        fake_app.router.add_post("/api/services/notify/mobile_app_iphone", notify)
        fake = TestServer(fake_app)
        await fake.start_server()
        self.vision.ai = ai.VisionAI(self.vision)
        self.vision.token = "test"
        self.vision.session = aiohttp.ClientSession()
        try:
            with patch.object(core, "HA_REST", str(fake.make_url("/api")).rstrip("/")):
                key = self.vision.client_key
                denied = await self.lan.get("/eacnvr/notify")
                self.assertEqual(denied.status, 403)
                settings = await (await self.lan.get("/eacnvr/notify?key=" + key)).json()
                self.assertEqual(settings["targets"], ["notify.mobile_app_iphone"])
                invalid = await self.lan.post("/eacnvr/notify?key=" + key,
                                              json={"target": "notify.other", "enabled": True, "labels": ["persona"]})
                self.assertEqual(invalid.status, 400)
                response = await self.lan.post("/eacnvr/notify?key=" + key,
                                               json={"target": "notify.mobile_app_iphone", "enabled": True,
                                                     "labels": ["persona"]})
                self.assertEqual(response.status, 200, await response.text())
                self.assertTrue((await response.json())["subscriptions"]["notify.mobile_app_iphone"]["enabled"])
                test = await self.lan.post("/eacnvr/notify-test?key=" + key,
                                           json={"target": "notify.mobile_app_iphone"})
                self.assertEqual(test.status, 200, await test.text())
                await self.vision.ai._notify_event({"label": "persona", "cam": self.cid, "camName": "Ingresso",
                                                    "start": int(time.time() * 1000)})
                await self.vision.ai._notify_event({"label": "animale", "cam": self.cid, "camName": "Ingresso",
                                                    "start": int(time.time() * 1000)})
                await self.vision.ai._notify_event({"label": "persona", "cam": self.cid, "camName": "Ingresso",
                                                    "start": int(time.time() * 1000)})
                self.assertEqual(len(sent), 2)
                self.assertIn("Ingresso", sent[1]["message"])
                target = "notify.mobile_app_iphone"
                zone = {"label": "persona", "cam": self.cid, "camName": "Sottotenda", "zones_only": True, "start": 1000}
                await self.vision.ai.set_notify({"target": target, "enabled": False, "labels": ["animale"], "zone_alerts": True})
                await self.vision.ai._notify_event(dict(zone, label="animale"))
                await self.vision.ai._notify_event(dict(zone, zones_only=False))
                self.assertEqual(len(sent), 2)
                await self.vision.ai._notify_event(zone)
                self.assertEqual(len(sent), 3)
                self.assertIn("Sottotenda", sent[-1]["message"])
                await self.vision.ai.set_notify({"target": target, "enabled": False, "labels": ["persona"], "zone_alerts": False})
                await self.vision.ai._notify_event(zone)
                self.assertEqual(len(sent), 3)
                self.assertEqual(sent[1]["data"]["url"], "eacvision://live?cam=" + self.cid)
        finally:
            await self.vision.session.close()
            self.vision.session = None
            await fake.close()

    async def test_seven_cameras_simultaneous_companion_and_ha(self):
        deliveries, signals = [], []
        async def services(_):
            return web.json_response([{"domain":"notify", "services":{"mobile_app_demo":{}}}])
        async def notify(request):
            deliveries.append(await request.json())
            return web.json_response([])
        async def signal(request):
            signals.append(await request.json())
            return web.json_response([])
        app = web.Application()
        app.router.add_get("/services", services)
        app.router.add_post("/services/notify/mobile_app_demo", notify)
        app.router.add_post("/events/eac_vision_ai", signal)
        async with TestServer(app) as fake, aiohttp.ClientSession() as session:
            with patch.object(core, "HA_REST", str(fake.make_url("/")).rstrip("/")):
                det = self.vision.ai = ai.VisionAI(self.vision)
                self.vision.session, self.vision.token = session, "test"
                det.config["zones_only"] = True
                det.config["notify"] = {"notify.mobile_app_demo": dict(enabled=False, zone_alerts=True)}
                now = int(time.time()*1000)
                worker = asyncio.create_task(det.dispatch_alerts())
                try:
                    for n in range(7):
                        cid = f"cam_{n:012x}"
                        self.vision.config["cameras"][cid] = {"name": str(n)}
                        ev = det.publish(cid, "persona", {"score": .9, "box": [.1,.1,.3,.6]},
                                         np.zeros((360,640,3), dtype=np.uint8), now)
                        det.queue_alert(ev)
                    async with asyncio.timeout(8):
                        while len(deliveries) < 7 or len(signals) < 7:
                            await asyncio.sleep(.02)
                    self.assertEqual(len(det.events()), 7)
                    self.assertEqual(len(signals), 7)
                    self.assertEqual(len(deliveries), 7)
                    self.assertEqual(len({d["data"]["url"] for d in deliveries}), 7)
                    self.assertEqual({d["data"]["tag"] for d in deliveries},
                                     {"eac-"+s["event_id"] for s in signals})
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                    self.vision.session = None


    async def test_alert_cursor_replay_and_retry(self):
        from unittest.mock import AsyncMock
        from contextlib import closing
        det = self.vision.ai = ai.VisionAI(self.vision)
        target = "notify.mobile_app_fake"
        det.config["notify"] = {target: dict(enabled=False, labels=["animale"], zone_alerts=True)}
        now = int(time.time()*1000)
        events = [dict(id=str(n), cam=str(n), label="persona", camName=str(n),
                       start=now, zones_only=True) for n in range(7)]
        for event in events + events:
            det.queue_alert(event)
        det.queue_alert(dict(events[0], id="8", label="animale"))
        key = self.vision.client_key
        async def page(cursor):
            return await (await self.lan.get(f"/eacnvr/events?key={key}&after_seq={cursor}&limit=5")).json()
        first = await page(0)
        self.assertEqual(len(first), 5)
        second = await page(first[-1]["seq"])
        self.assertEqual([e["id"] for e in first + second], list("0123456"))
        self.assertFalse(await page(second[-1]["seq"]))
        def pending(d):
            with closing(d.alert_db()) as db:
                return db.execute("""SELECT seq,target,tries,created,body FROM deliveries
                    JOIN alerts USING(seq) WHERE due IS NOT NULL""").fetchall()
        self.assertEqual(len(pending(det)), 7)
        self.assertEqual(sum(r["companion"] for r in det.alert_page(0, 100, target)), 7)
        self.assertFalse(any(r["companion"] for r in det.alert_page(0, 100, "another")))
        det.send_notify = AsyncMock(side_effect=TimeoutError)
        await det.dispatch_one(*pending(det)[0])
        self.assertEqual(len(pending(det)), 7)
        det = ai.VisionAI(self.vision)
        det.config["notify"] = {target: dict(enabled=False, labels=["persona"], zone_alerts=True)}
        det.send_notify = AsyncMock()
        await asyncio.gather(*(det.dispatch_one(*r) for r in pending(det)))
        self.assertEqual(det.send_notify.await_count, 7)
        self.assertFalse(pending(det))
        await det._notify_event(events[0])
        self.assertEqual(det.send_notify.await_count, 7)


    async def test_ai_timeline_reads_events_for_selected_day(self):
        self.vision.ai = ai.VisionAI(self.vision)
        now = int(time.time() * 1000)
        event = self.vision.ai.publish(self.cid, "persona", {"score": .9, "box": [.1, .1, .3, .6]},
                                       np.zeros((360, 640, 3), dtype=np.uint8), now)
        day = time.strftime("%Y-%m-%d", time.localtime(now / 1000))
        url = f"/api/ai/events?cam={self.cid}&day={day}"
        result = await (await self.ingress.get(url)).json()
        self.assertEqual([item["id"] for item in result], [event["id"]])
        self.assertEqual((await self.ingress.get(url.replace(day, "invalid"))).status, 400)
        path = self.vision.ai.event_root / day / "eventi.jsonl"
        path.write_text(json.dumps(event) + "\n", encoding="utf-8")
        self.vision.ai.recent.clear()
        persisted = await (await self.ingress.get(url)).json()
        self.assertEqual([item["id"] for item in persisted], [event["id"]])

    async def test_onvif_changes_are_detected_without_saving_credentials(self):
        self.entry["data"]["password"] = "updated"
        self.write_entries()
        restarted = []
        async def restart():
            restarted.append(True)
        async def states():
            return self.vision.states
        self.vision.restart_relay = restart
        self.vision.ha_states = states
        await self.vision.refresh_ha()
        self.assertEqual(restarted, [True])
        self.assertIn("updated@", self.vision.sources[self.cid])
        self.assertNotIn("updated", self.vision.config_path.read_text(encoding="utf-8"))
        self.assertFalse(self.vision.sync_discovery())

    async def test_each_onvif_entity_uses_its_own_profile(self):
        self.vision.registry.append({"entity_id": "camera.front_sub", "platform": "onvif",
                                     "device_id": "dev1", "config_entry_id": "front-entry",
                                     "unique_id": "mac#profile_sub"})
        self.vision.states["camera.front_sub"] = {"entity_id": "camera.front_sub", "attributes": {}}
        self.assertTrue(self.vision.sync_discovery())
        other = core.camera_id("camera.front_sub")
        self.assertTrue(self.vision.sources[other].endswith("subtype=profile_sub"))
        self.assertNotEqual(self.vision.sources[other], self.vision.sources[self.cid])

    async def test_audio_only_does_not_count_as_video(self):
        v, c = self.vision, self.cid
        reader = asyncio.StreamReader()
        proc = SimpleNamespace(stdout=reader, returncode=None)
        v.recorders[c] = proc
        v.record_progress[c] = time.monotonic() - 50
        reader.feed_data(b"frame=0\nout_time_ms=12000\nframe=0\nout_time_ms=22000\n")
        reader.feed_eof()
        await v.watch_progress(c, proc)
        self.assertNotIn(c, v.frames_at)
        self.assertFalse(v.writing_video(c))
        self.assertGreater(time.monotonic() - v.record_progress[c], 45)
        v.recorders.clear()

    async def test_recording_requires_recent_closed_video(self):
        v, c = self.vision, self.cid
        reader = asyncio.StreamReader()
        proc = SimpleNamespace(stdout=reader, returncode=None)
        v.recorders[c] = proc
        v.recorder_started[c] = time.monotonic() - 100
        reader.feed_data(b"frame=30\n2026-12-20_23-59-30.mp4\n2026-12-21_00-00-00.mp4\n")
        reader.feed_eof()
        self.assertTrue(v.clip_stalled(c))
        with patch.object(core, "recorded_samples", side_effect=[True,False]):
            await v.watch_progress(c, proc, Path(self.temp.name))
        self.assertEqual(v.last_clip[c][1], "2026-12-20_23-59-30.mp4")
        self.assertTrue(v.writing_video(c))
        v.last_clip[c] = (time.monotonic()-86, v.last_clip[c][1])
        self.assertFalse(v.writing_video(c))
        v.recorder_failure(c)
        v.recorder_failure(c)
        self.assertGreater(v.record_fallback_until[c], time.monotonic())
        self.assertNotIn("other", v.record_fallback_until)
        v.recorders.clear()

    async def test_stalled_h24_recorder_is_restarted(self):
        self.vision.config["cameras"][self.cid]["mode"] = "continuous"
        self.vision.set_storage(str(core.MEDIA / "nas"), 7, 0)
        self.vision.relay = SimpleNamespace(returncode=None)
        self.vision.recorders[self.cid] = SimpleNamespace(returncode=None)
        self.vision.record_progress[self.cid] = time.monotonic() - 50
        stopped = asyncio.Event()

        async def fake_stop(cid):
            self.vision.recorders.pop(cid, None)
            stopped.set()

        self.vision.stop_recorder = fake_stop
        task = asyncio.create_task(self.vision.record_loop())
        try:
            await asyncio.wait_for(stopped.wait(), 2)
            self.assertEqual(self.vision.record_errors[self.cid], "Stream bloccato: nuovo tentativo")
            self.assertGreater(self.vision.retry_at[self.cid], time.monotonic())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_camera_online_follows_real_frames_not_recorder_process(self):
        cam = self.vision.config["cameras"][self.cid]
        cam["mode"] = "continuous"
        # senza disco il registratore non segue la telecamera: stato sconosciuto
        self.assertIsNone(self.vision.camera_online(self.cid, cam))
        self.vision.set_storage(str(core.MEDIA / "nas"), 7, 0)
        self.vision.relay = SimpleNamespace(returncode=None)
        self.assertFalse(self.vision.camera_online(self.cid, cam))
        # prima registrazione dopo l'avvio: fino a 30 s per ricevere il primo fotogramma
        self.vision.recorders[self.cid] = SimpleNamespace(returncode=None)
        self.vision.recorder_started[self.cid] = time.monotonic() - 5
        self.assertTrue(self.vision.camera_online(self.cid, cam))
        # il processo riparte continuamente ma i fotogrammi non arrivano: dopo 30 s è staccata
        self.vision.recorder_started[self.cid] = time.monotonic() - 31
        self.assertFalse(self.vision.camera_online(self.cid, cam))
        # arrivano i fotogrammi: online finché continuano, anche se nel frattempo il processo riparte
        class Progress:
            lines = [b"frame=5\n", b"out_time_ms=1500\n", b"progress=continue\n"]

            async def readline(self):
                return self.lines.pop(0) if self.lines else b""

        await self.vision.watch_progress(self.cid, SimpleNamespace(stdout=Progress()))
        await asyncio.sleep(0)
        self.vision.recorder_started[self.cid] = time.monotonic()
        self.assertTrue(self.vision.camera_online(self.cid, cam))
        key = self.vision.client_key
        cams = await (await self.lan.get("/eacnvr/cameras?key=" + key)).json()
        self.assertTrue(cams["cams"][0]["online"])
        status = await (await self.ingress.get("/api/status")).json()
        self.assertTrue(status["cameras"][0]["online"])
        # staccata: il processo può restare attivo, ma senza fotogrammi è offline e ci resta
        self.vision.frames_at[self.cid] = time.monotonic() - 21
        self.vision.recorder_started[self.cid] = time.monotonic()
        self.assertFalse(self.vision.camera_online(self.cid, cam))
        self.vision.failed_cameras.add(self.cid)
        self.vision.frames_at.pop(self.cid)
        self.assertFalse(self.vision.camera_online(self.cid, cam))
        # ricollegata: online appena tornano i fotogrammi
        Progress.lines = [b"frame=6\n", b"out_time_ms=3000\n"]
        await self.vision.watch_progress(self.cid, SimpleNamespace(stdout=Progress()))
        await asyncio.sleep(0)
        self.assertTrue(self.vision.camera_online(self.cid, cam))
        self.assertNotIn(self.cid, self.vision.failed_cameras)
        # registrazione spenta per quella telecamera: stato sconosciuto, il live resta possibile
        cam["mode"] = "off"
        self.assertIsNone(self.vision.camera_online(self.cid, cam))

    async def test_recorder_regularises_timing_on_the_arrival_clock(self):
        self.vision.config["cameras"][self.cid]["mode"] = "continuous"
        self.vision.set_storage(str(core.MEDIA / "nas"), 7, 0)
        started = []

        async def fake_exec(*args, **kwargs):
            started.append(args)
            return SimpleNamespace(returncode=None, stdout=None)

        with patch.object(core.asyncio, "create_subprocess_exec", fake_exec):
            await self.vision.start_recorder(self.cid, self.vision.storage_root())
        args = started[0]
        # l'orologio di arrivo non dipende dall'orologio RTSP della telecamera…
        self.assertEqual(args.count("-use_wallclock_as_timestamps"), 1)
        # …e il filtro porta fotogrammi e audio a un ritmo regolare senza perderne l'allineamento
        self.assertEqual(args[args.index("-bsf:v") + 1], core.VIDEO_TIMING)
        self.assertEqual(args[args.index("-bsf:a") + 1], core.AUDIO_TIMING)
        for expression in (core.VIDEO_TIMING, core.AUDIO_TIMING):
            self.assertTrue(expression.startswith("setts=dts='if(lt(N,8),DTS,"))
            self.assertIn("':pts='PTS+(", expression)
            # dentro le espressioni niente virgolette né spazi: FFmpeg le legge come un valore solo
            self.assertNotIn("'", expression[len("setts=dts='"):expression.index("':pts='")])
        self.assertNotIn(" ", core.VIDEO_TIMING + core.AUDIO_TIMING)

    async def test_timeline_uses_fixed_latency_for_arrival_clock_recordings(self):
        self.vision.set_storage(str(core.MEDIA / "nas"), 7, 0)
        self.vision.config["latency"] = 10       # le registrazioni vecchie restavano indietro di 10 s
        folder = core.MEDIA / "nas" / self.cid
        folder.mkdir(parents=True)
        for hour in range(24):
            for minute in (0, 30):
                (folder / f"2026-12-10_{hour:02d}-{minute:02d}-00.mp4").write_bytes(b"demo")

        def recorded_with_arrival_clock(path):
            return path.name >= "2026-12-10_15-30-00.mp4"

        with patch.object(core, "arrival_clock_file", side_effect=recorded_with_arrival_clock) as probe:
            items = {item["name"]: item["start"] for item in self.vision.segments(self.cid, "2026-12-10")}
            # finché sul disco restano registrazioni vecchie, la correzione a mano serve ancora
            self.assertTrue(self.vision.manual_latency_in_use())
        clock = lambda name: datetime.strptime(name[:19], "%Y-%m-%d_%H-%M-%S").timestamp()  # noqa: E731
        self.assertEqual(items["2026-12-10_15-00-00.mp4"], clock("2026-12-10_15-00-00") - 10)
        self.assertEqual(items["2026-12-10_15-30-00.mp4"], clock("2026-12-10_15-30-00") - core.ARRIVAL_LATENCY)
        self.assertEqual(items["2026-12-10_23-30-00.mp4"], clock("2026-12-10_23-30-00") - core.ARRIVAL_LATENCY)
        # i file sono in ordine di tempo: basta una ricerca binaria, non leggere ogni file
        self.assertLessEqual(probe.call_count, 8)
        # telecamera senza registrazioni nuove (staccata da prima): resta la correzione scelta
        other = core.camera_id("camera.back")
        self.vision.config["cameras"][other] = {"entity_id": "camera.back", "name": "Retro", "mode": "continuous"}
        self.assertEqual(self.vision.arrival_clock_start(other), float("inf"))

    async def test_ai_waits_for_a_detached_camera_without_starting_its_decoder(self):
        self.vision.config["cameras"][self.cid]["mode"] = "continuous"
        self.vision.set_storage(str(core.MEDIA / "nas"), 7, 0)
        self.vision.relay = SimpleNamespace(returncode=None)
        self.vision.ai = detector = ai.VisionAI(self.vision)
        detector.detector = SimpleNamespace(device="CPU · prova")
        detector.reconcile_interval = 0.02
        started = []

        async def fake_watch(cid, stream):
            started.append(cid)
            await asyncio.sleep(3600)

        detector.watch = fake_watch
        detector.low_streams[self.cid] = "ai_" + self.cid
        detector.low_retry_at[self.cid] = time.monotonic() + 3600
        with patch.object(core, "memory_available_mb", lambda: 4096):
            task = asyncio.create_task(detector.reconcile())
            try:
                await asyncio.sleep(0.05)
                # nessun registratore: per l'AI la telecamera è staccata, niente decodifiche né errori
                self.assertEqual(started, [])
                self.assertFalse((await detector.wait_state(0, 0))["cams"][self.cid]["watching"])
                # torna a mandare fotogrammi: riparte da sola, con il profilo leggero da riprovare subito
                self.vision.recorders[self.cid] = SimpleNamespace(returncode=None)
                self.vision.recorder_started[self.cid] = time.monotonic()
                detector.runtime[self.cid] = {"error": "Video AI: TimeoutError", "watching": False, "counts": dict.fromkeys(ai.LABELS, 0),
                                              "motion": False, "tracks": {}, "last_infer": 0, "frames": 0, "inferences": 0, "last_frame": 0}
                await asyncio.sleep(0.1)
                self.assertEqual(started, [self.cid])
                self.assertNotIn(self.cid, detector.low_retry_at)
                self.assertEqual(detector.runtime[self.cid]["error"], "")
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await detector.stop()

    async def test_active_recording_hides_only_current_file(self):
        self.vision.set_storage(str(core.MEDIA / "nas"), 7, 0)
        folder = core.MEDIA / "nas" / self.cid
        folder.mkdir()
        old = folder / "2026-11-21_23-55-00.mp4"
        current = folder / "2026-11-22_00-00-00.mp4"
        old.write_bytes(b"finished")
        current.write_bytes(b"still writing")
        self.vision.recorders[self.cid] = SimpleNamespace(returncode=None)
        self.assertEqual([item["name"] for item in self.vision.segments(self.cid, "2026-11-21")], [old.name])
        self.assertEqual(self.vision.segments(self.cid, "2026-11-22"), [])
        self.assertEqual(self.vision.days(self.cid), [{"day": "2026-11-21"}])
        self.assertEqual((await self.ingress.get(f"/api/recording/{self.cid}/{old.name}")).status, 200)
        self.assertEqual((await self.ingress.get(f"/api/recording/{self.cid}/{current.name}")).status, 404)

    async def test_live_websocket_is_relayed_to_client(self):
        self.vision.relay = SimpleNamespace(returncode=None)
        self.vision.session = aiohttp.ClientSession()

        async def fake_go2rtc(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await ws.send_json({"type": "mse", "value": "video/mp4; codecs=\"avc1.640029\""})
                    await ws.send_bytes(b"fmp4")
            return ws

        app = web.Application()
        app.router.add_get("/api/ws", fake_go2rtc)
        fake = TestServer(app)
        await fake.start_server()
        old_api = server.GO_API
        server.GO_API = str(fake.make_url("/")).rstrip("/")
        try:
            async with self.lan.ws_connect(f"/eacnvr/live?src={self.cid}&key={self.vision.client_key}") as ws:
                await ws.send_json({"type": "mse", "value": "avc1.640029"})
                self.assertEqual((await ws.receive(timeout=3)).json()["type"], "mse")
                self.assertEqual((await ws.receive(timeout=3)).data, b"fmp4")
        finally:
            server.GO_API = old_api
            await self.vision.session.close()
            await fake.close()

    async def test_grid_uses_light_onvif_profile_when_asked(self):
        self.vision.relay = SimpleNamespace(returncode=None)
        self.vision.session = aiohttp.ClientSession()
        self.vision.ai = SimpleNamespace(low_streams={self.cid: "ai_" + self.cid})
        sources = []

        async def fake_go2rtc(request):
            sources.append(request.query["src"])
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await ws.send_bytes(b"fmp4")
            return ws

        app = web.Application()
        app.router.add_get("/api/ws", fake_go2rtc)
        fake = TestServer(app)
        await fake.start_server()
        old_api = server.GO_API
        server.GO_API = str(fake.make_url("/")).rstrip("/")
        try:
            cams = await (await self.lan.get(f"/eacnvr/cameras?key={self.vision.client_key}")).json()
            self.assertTrue(next(c for c in cams["cams"] if c["id"] == self.cid)["sub"])
            for query in ("&sub=1", ""):
                async with self.lan.ws_connect(f"/eacnvr/live?src={self.cid}{query}&key={self.vision.client_key}") as ws:
                    await ws.send_json({"type": "mse", "value": "avc1.640029"})
                    self.assertEqual((await ws.receive(timeout=3)).data, b"fmp4")
            self.assertEqual(sources, ["ai_" + self.cid, self.cid])
        finally:
            server.GO_API = old_api
            await self.vision.session.close()
            await fake.close()

    async def test_live_websocket_repairs_ezviz_hevc_size(self):
        import hevcfix
        data = Path(__file__).resolve().parent / "data"
        init = (data / "ezviz_init.mp4").read_bytes()
        fragment = (data / "ezviz_fragment.m4s").read_bytes()
        self.vision.relay = SimpleNamespace(returncode=None)
        self.vision.session = aiohttp.ClientSession()

        async def fake_go2rtc(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await ws.send_json({"type": "mse", "value": "video/mp4; codecs=\"hvc1.1.6.L153.B0\""})
                    await ws.send_bytes(init)
                    await ws.send_bytes(fragment)
            return ws

        app = web.Application()
        app.router.add_get("/api/ws", fake_go2rtc)
        fake = TestServer(app)
        await fake.start_server()
        old_api = server.GO_API
        server.GO_API = str(fake.make_url("/")).rstrip("/")
        try:
            async with self.lan.ws_connect(f"/eacnvr/live?src={self.cid}&key={self.vision.client_key}") as ws:
                await ws.send_json({"type": "mse", "value": "hvc1.1.6.L153.B0"})
                self.assertEqual((await ws.receive(timeout=3)).json()["type"], "mse")
                repaired = (await ws.receive(timeout=3)).data
                info = hevcfix.sps_info(hevcfix.init_parameter_sets(repaired)[33])
                self.assertEqual((info["width"], info["height"]), (1920, 1080))
                self.assertEqual((await ws.receive(timeout=3)).data, fragment)
        finally:
            server.GO_API = old_api
            await self.vision.session.close()
            await fake.close()

    async def test_live_websocket_repairs_hevc_when_first_piece_has_no_parameter_sets(self):
        # go2rtc can send moof and mdat as separate messages: the size is in the second one
        import hevcfix
        data = Path(__file__).resolve().parent / "data"
        init = (data / "ezviz_init.mp4").read_bytes()
        fragment = (data / "ezviz_fragment.m4s").read_bytes()
        cut = fragment.index(b"mdat") - 4
        head, tail = fragment[:cut], fragment[cut:]
        self.assertFalse(hevcfix.has_parameter_sets(head))
        self.assertTrue(hevcfix.has_parameter_sets(tail))
        server.HEVC_FIXES.clear()
        self.vision.relay = SimpleNamespace(returncode=None)
        self.vision.session = aiohttp.ClientSession()

        async def fake_go2rtc(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await ws.send_json({"type": "mse", "value": "video/mp4; codecs=\"hvc1.1.6.L153.B0\""})
                    await ws.send_bytes(init)
                    await ws.send_bytes(head)
                    await ws.send_bytes(tail)
            return ws

        app = web.Application()
        app.router.add_get("/api/ws", fake_go2rtc)
        fake = TestServer(app)
        await fake.start_server()
        old_api = server.GO_API
        server.GO_API = str(fake.make_url("/")).rstrip("/")
        try:
            async with self.lan.ws_connect(f"/eacnvr/live?src={self.cid}&key={self.vision.client_key}") as ws:
                await ws.send_json({"type": "mse", "value": "hvc1.1.6.L153.B0"})
                self.assertEqual((await ws.receive(timeout=3)).json()["type"], "mse")
                repaired = (await ws.receive(timeout=3)).data
                info = hevcfix.sps_info(hevcfix.init_parameter_sets(repaired)[33])
                self.assertEqual((info["width"], info["height"]), (1920, 1080))
                self.assertEqual((await ws.receive(timeout=3)).data, head)
                self.assertEqual((await ws.receive(timeout=3)).data, tail)
        finally:
            server.GO_API = old_api
            await self.vision.session.close()
            await fake.close()

    async def test_home_assistant_onvif_and_motion_events(self):
        async def states(_request):
            return web.json_response([
                {"entity_id": "camera.front", "state": "idle", "attributes": {"friendly_name": "Ingresso"}},
                {"entity_id": "binary_sensor.front_motion", "state": "off", "attributes": {"device_class": "motion"}},
            ])

        async def websocket(_request):
            ws = web.WebSocketResponse()
            await ws.prepare(_request)
            await ws.send_json({"type": "auth_required"})
            async for msg in ws:
                data = msg.json()
                if data.get("type") == "auth":
                    await ws.send_json({"type": "auth_ok"})
                elif data.get("type") == "config/entity_registry/list":
                    await ws.send_json({"id": 1, "type": "result", "success": True, "result": self.vision.registry})
                elif data.get("type") == "subscribe_events":
                    await ws.send_json({"id": 1, "type": "result", "success": True, "result": None})
                    await ws.send_json({"id": 1, "type": "event", "event": {"data": {
                        "entity_id": "binary_sensor.front_motion", "new_state": {
                            "entity_id": "binary_sensor.front_motion", "state": "on", "attributes": {"device_class": "motion"},
                        },
                    }}})
            return ws

        app = web.Application()
        app.router.add_get("/core/api/states", states)
        app.router.add_get("/core/websocket", websocket)
        fake = TestServer(app)
        await fake.start_server()
        old_rest, old_ws = core.HA_REST, core.HA_WS
        core.HA_REST = str(fake.make_url("/core/api")).rstrip("/")
        core.HA_WS = str(fake.make_url("/core/websocket")).replace("http://", "ws://")
        self.vision.token = "test-token"
        self.vision.session = aiohttp.ClientSession()
        task = asyncio.create_task(self.vision.ha_loop())
        try:
            async def seen_motion():
                while self.vision.states.get("binary_sensor.front_motion", {}).get("state") != "on":
                    await asyncio.sleep(.01)
            await asyncio.wait_for(seen_motion(), 3)
            self.assertTrue(self.vision.motion_active(self.cid, self.vision.config["cameras"][self.cid]))
            self.assertEqual(self.vision.ha_error, "")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await self.vision.session.close()
            await fake.close()
            core.HA_REST, core.HA_WS = old_rest, old_ws


    def _fresh_ai(self):
        self.vision.ai = ai.VisionAI(self.vision)
        detector = self.vision.ai
        detector.runtime[self.cid] = {"counts": dict.fromkeys(ai.LABELS, 0), "tracks": {}}
        return detector

    async def test_still_scene_waits_for_safety_check_only(self):
        self.assertFalse(ai.should_queue_frame(False, 1000, 2500, still=True))
        self.assertTrue(ai.should_queue_frame(False, 1000, 1000 + ai.STILL_INTERVAL_MS, still=True))
        self.assertTrue(ai.should_queue_frame(True, 1000, 1333, still=True))

    def test_small_far_activity_is_looked_at_often_and_zoomed(self):
        self.assertTrue(ai.should_queue_frame(False, 1000, 1000 + ai.ACTIVE_INTERVAL_MS, 2500, active=True))
        self.assertFalse(ai.should_queue_frame(False, 1000, 1500, 2500, active=True))
        previous = np.full((180, 320), 120, np.uint8)
        current = previous.copy()
        current[20:28, 290:293] = 200  # a person a few pixels tall past the gate
        pooled, box = ai.micro_activity(current, previous)
        self.assertEqual(pooled.shape, (90, 160))
        self.assertTrue(pooled[10:14, 145:147].any())
        self.assertIsNotNone(box)
        self.assertGreater(box[0], .85)
        self.assertEqual(ai.focus_box(box), box)
        noisy = previous.copy()
        noisy[::7, ::7] = 200  # isolated sensor noise is not activity
        self.assertIsNone(ai.micro_activity(noisy, previous)[1])
        self.assertIsNone(ai.micro_activity(np.full((180, 320), 220, np.uint8), previous)[1])
        self.assertIsNone(ai.focus_box([0, 0, .8, .8]))

    async def test_second_look_rejects_small_false_person(self):
        detector = self._fresh_ai()
        detector.detector = type("Model", (), {"verify": lambda self, frame, det: None})()
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        for index, x in enumerate((.20, .23, .26)):
            detector.follow(self.cid, frame, mask, at + index * 400,
                            [{"label": "persona", "score": .80, "box": [x, .4, .04, .12]}])
        self.assertEqual(detector.events(), [])

    async def test_second_look_turns_small_person_into_animal(self):
        detector = self._fresh_ai()
        cat = {"label": "animale", "score": .7, "box": [.21, .4, .05, .1]}
        detector.detector = type("Model", (), {"verify": lambda self, frame, det: cat})()
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        for index, x in enumerate((.20, .23)):
            detector.follow(self.cid, frame, mask, at + index * 400,
                            [{"label": "persona", "score": .80, "box": [x, .4, .04, .12]}])
        self.assertEqual([event["label"] for event in detector.events()], ["animale"])

    async def test_pick_verified_prefers_close_up_animal(self):
        det = {"label": "persona", "score": .7, "box": [.5, .5, .05, .1]}
        near = [{"label": "persona", "score": .65, "box": [.5, .5, .05, .1]},
                {"label": "animale", "score": .45, "box": [.5, .51, .05, .09]}]
        self.assertEqual(ai.pick_verified(det, near)["label"], "animale")
        self.assertIsNone(ai.pick_verified(det, [{"label": "persona", "score": .5, "box": det["box"]}]))

    async def test_vehicle_cold_start_flicker_and_crop_do_not_open_events(self):
        detector = self.fresh_detector()
        at = int(time.time() * 1000)
        frame = np.zeros((360, 640, 3), np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        # Alternating scores, small jitter and a crop hiding one side of the car.
        for i in range(24):
            left = [.20, .204, .193, .20, .29, .20][i % 6]
            cars = [{"label":"veicolo","box":[left,.3,.56-left,.27],"score":.94 if i % 2 else .59},
                    {"label":"veicolo","box":[.6,.2,.3,.25],"score":.62 if i % 2 else .96}]
            detector.follow(self.cid, frame, mask, at + i * 400, cars)
        self.assertEqual(len(detector.events()), 0)

    async def test_vehicle_departure_after_idle_and_person_alongside(self):
        detector = self.fresh_detector()
        at = int(time.time() * 1000)
        frame = np.zeros((360, 640, 3), np.uint8)
        mask = np.zeros((90, 160), dtype=bool)
        car = {"label":"veicolo","box":[.15,.3,.35,.28],"score":.94}
        for i in range(7):
            detector.follow(self.cid, frame, mask, at + i * 4000, [car], idle=True)
        self.assertTrue(ai.parked(detector.runtime[self.cid]["static"], "veicolo", car["box"]))
        mask[:] = True
        person = {"label":"persona","box":[.47,.15,.11,.52],"score":.89}
        for i in range(3):
            detector.follow(self.cid, frame, mask, at + 24500 + i * 500, [car, person])
        self.assertEqual([e["label"] for e in detector.events()], ["persona"])
        for i, x in enumerate((.17,.19,.21,.23,.25,.27)):
            detector.follow(self.cid, frame, mask, at + 27000 + i * 500, [dict(car,box=[x,.3,.35,.28])])
        self.assertEqual(sorted(e["label"] for e in detector.events()), ["persona","veicolo"])

    async def test_vehicle_leaving_parking_has_one_last_frame(self):
        detector = self.fresh_detector()
        frame = np.zeros((360, 640, 3), np.uint8)
        mask = np.zeros((90, 160), bool)
        at = int(time.time() * 1000)
        for i in range(7):
            detector.follow(self.cid, frame, mask, at+i*4000, [
                {"label":"veicolo","box":[.52,.46,.34,.23],"score":.9}], idle=True)
        mask[:] = True
        detector.follow(self.cid, frame, mask, at+25500, [
            {"label":"veicolo","box":[.63,.46,.34,.23],"score":.91}])
        self.assertEqual([d["label"] for d in detector.events()], ["veicolo"])

    async def test_vehicle_moving_beside_more_confident_parked_car(self):
        detector = self.fresh_detector()
        frame = np.zeros((360, 640, 3), np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        for i, x in enumerate((.53,.59,.65,.71)):
            detector.follow(self.cid, frame, mask, at + i*500, [
                {"label":"veicolo","box":[.15,.56,.34,.23],"score":.98},
                {"label":"veicolo","box":[x,.27,.12,.1],"score":.72}])
        self.assertEqual(len(detector.events()), 1)
        self.assertGreater(detector.events()[0]["box"][0], .5)

    async def test_vehicle_reclassified_from_stationary_object_needs_travel(self):
        detector = self.fresh_detector()
        at = int(time.time() * 1000)
        detector.second_look = lambda frame, d: dict(d, label="veicolo")
        for i in range(3):
            detector.follow(self.cid, np.zeros((360,640,3), np.uint8), np.ones((90,160),bool),
                            at+i*400, [{"label":"animale","box":[.3,.3,.15,.1],"score":.86}])
        self.assertEqual(detector.events(), [])


    async def test_parked_vehicle_does_not_open_event(self):
        detector = self._fresh_ai()
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        car = [{"label": "veicolo", "score": .9, "box": [.5, .4, .3, .5]}]
        memory = detector.runtime[self.cid].setdefault("static", {})
        for step in range(6):
            ai.remember(memory, "veicolo", car, at - 30000 + step * 5000)
        detector.follow(self.cid, frame, mask, at, car)
        detector.follow(self.cid, frame, mask, at + 400, car)
        self.assertEqual(detector.events(), [])

    async def test_active_event_absorbs_other_label_on_same_object(self):
        detector = self._fresh_ai()
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        dog = {"label": "animale", "score": .8, "box": [.3, .4, .3, .5]}
        detector.follow(self.cid, frame, mask, at, [dog])
        detector.follow(self.cid, frame, mask, at + 400, [{**dog, "box": [.33, .4, .3, .5]}])
        lookalike = {"label": "persona", "score": .7, "box": [.34, .4, .3, .5]}
        for step in (800, 1200, 1600):
            detector.follow(self.cid, frame, mask, at + step, [lookalike])
        self.assertEqual([event["label"] for event in detector.events()], ["animale"])

    async def test_recent_events_cached_until_journal_changes(self):
        detector = self._fresh_ai()
        calls = []
        original = Path.read_text
        def counting(path, *args, **kwargs):
            calls.append(path)
            return original(path, *args, **kwargs)
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        mask = np.ones((90, 160), dtype=bool)
        at = int(time.time() * 1000)
        person = [{"label": "persona", "score": .88, "box": [.2, .1, .3, .7]}]
        detector.follow(self.cid, frame, mask, at, person)
        detector.follow(self.cid, frame, mask, at + 400, person)
        detector.events()
        with patch.object(Path, "read_text", counting):
            detector.events()
            detector.events()
        self.assertEqual(calls, [])


class ControlsPtzTest(unittest.IsolatedAsyncioTestCase):
    """PTZ diretto sul cloud EZVIZ: la sessione salvata da Home Assistant è scaduta, col token di rinnovo se ne
    ottiene una nuova (una volta sola) e se scade nel frattempo si rinnova e si riprova."""

    async def test_cloud_ptz_renews_the_session(self):
        import controls
        calls, expired = [], [False]

        async def login(request):
            form = await request.post()
            calls.append(("login", form.get("refreshSessionId"), request.headers.get("sessionId")))
            return web.json_response({"meta": {"code": 200}, "sessionInfo": {"sessionId": "NEW", "refreshSessionId": "RF2"}})

        async def ptz(request):
            form = await request.post()
            calls.append(("ptz", request.match_info["serial"], request.headers.get("sessionId"), form.get("action")))
            if request.headers.get("sessionId") != "NEW" or expired[0]:
                expired[0] = False
                return web.json_response({"meta": {"code": 401}}, status=401)
            return web.json_response({"meta": {"code": 200}})

        app = web.Application()
        app.router.add_put("/v3/apigateway/login", login)
        app.router.add_put("/v3/devices/{serial}/ptzControl", ptz)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".storage").mkdir()
            saved = {"session_id": "OLD", "rf_session_id": "RF1", "url": str(client.make_url("")).rstrip("/")}
            (Path(tmp) / ".storage" / "core.config_entries").write_text(
                json.dumps({"data": {"entries": [{"domain": "ezviz", "data": saved}]}}), encoding="utf-8")
            with patch.object(controls, "HA_CONFIG", Path(tmp)):
                c = controls.Controls(SimpleNamespace(session=client.session), "", "", "")
                await c.cloud_ptz("SER1", "up", "start")
                await c.cloud_ptz("SER1", "up", "stop")
                # rinnovo col token di Home Assistant (la sessione vecchia nell'intestazione), poi la sessione nuova
                self.assertEqual(calls, [("login", "RF1", "OLD"), ("ptz", "SER1", "NEW", "START"), ("ptz", "SER1", "NEW", "STOP")])
                expired[0] = True
                await c.cloud_ptz("SER1", "down", "start")
                self.assertEqual(calls[3:], [("ptz", "SER1", "NEW", "START"), ("login", "RF1", "OLD"), ("ptz", "SER1", "NEW", "START")])

    async def test_quick_tap_stop_is_not_lost_while_start_is_running(self):
        # Web: tocco breve su PTZ. Lo stop arrivava mentre l'avvio verso il cloud era in corso e veniva
        # ignorato: la camera girava fino al fermo di sicurezza.
        import controls
        c = controls.Controls(SimpleNamespace(session=None, token="t", states={}, registry=[]), "", "", "")
        sent = []

        async def slow_cloud(serial, direction, action):
            if action == "start":
                await asyncio.sleep(.2)
            sent.append(action)
        c.cloud_ptz = slow_cloud
        c.quick = lambda cid: {"ptz": {d: "button.x_" + d for d in controls.PTZ_DIRS}, "siren": "", "light": ""}
        c.ezviz_serial_for = lambda cid: "SER1"
        c.ezviz_cloud = lambda: {"url": "x"}
        start = asyncio.create_task(c.ptz("cam_a", "down", "start"))
        await asyncio.sleep(.01)
        await c.ptz("cam_a", "down", "stop")
        await start
        self.assertEqual(sent, ["start", "stop"])
        self.assertNotIn("cam_a", c._cloud_moving)
        for task in c._cloud_stop.values():
            task.cancel()

    async def test_siren_sounds_even_when_camera_alarm_sound_is_silent(self):
        import controls
        states = {"select.entrata_alarm_sound_mode": {"state": "silent"}, "siren.entrata": {"state": "off"}}
        c = controls.Controls(SimpleNamespace(session=None, token="t", states=states, registry=[]), "", "", "")
        calls = []

        async def call(domain, service, data):
            calls.append((domain, service, data.get("option")))
        c.call = call
        c.quick = lambda cid: {"siren": "siren.entrata", "light": "", "ptz": {}}
        c.entities_for = lambda cid: [{"entity_id": "select.entrata_alarm_sound_mode", "translation_key": "alarm_sound_mode"},
                                      {"entity_id": "siren.entrata"}]
        await c.siren("cam_e", True)
        self.assertEqual(calls, [("select", "select_option", "intensive"), ("siren", "turn_on", None)])
        task = c._siren_restore["cam_e"][2]
        await c.siren("cam_e", False)
        # spenta a mano: il suono dell'allarme torna com'era (entro un paio di secondi)
        await asyncio.wait_for(task, timeout=6)
        self.assertEqual(calls[-1], ("select", "select_option", "silent"))

    async def test_cloud_ptz_without_renewal_token(self):
        import controls
        app = web.Application()
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".storage").mkdir()
            (Path(tmp) / ".storage" / "core.config_entries").write_text(json.dumps({"data": {"entries": [
                {"domain": "ezviz", "data": {"session_id": "OLD", "url": str(client.make_url("")).rstrip("/")}}]}}), encoding="utf-8")
            with patch.object(controls, "HA_CONFIG", Path(tmp)):
                c = controls.Controls(SimpleNamespace(session=client.session), "", "", "")
                with self.assertRaisesRegex(RuntimeError, "token di rinnovo"):
                    await c.cloud_ptz("SER1", "up", "start")


if __name__ == "__main__":
    unittest.main()


class HevcFixTest(unittest.TestCase):
    def test_ezviz_wrong_sdp_size_is_repaired_for_iphone(self):
        import hevcfix
        data = Path(__file__).resolve().parent / "data"
        init = (data / "ezviz_init.mp4").read_bytes()
        fragment = (data / "ezviz_fragment.m4s").read_bytes()
        announced = hevcfix.sps_info(hevcfix.init_parameter_sets(init)[33])
        self.assertEqual((announced["width"], announced["height"]), (2560, 1440))
        fix = hevcfix.needed_fix(init, fragment)
        self.assertIsNotNone(fix)
        repaired = hevcfix.fix_init(init, fix)
        real = hevcfix.sps_info(hevcfix.init_parameter_sets(repaired)[33])
        self.assertEqual((real["width"], real["height"]), (1920, 1080))
        self.assertIsNone(hevcfix.needed_fix(repaired, fragment))
        self.assertIn(b"\x07\x80\x04\x38", repaired)  # sample entry 1920x1080
        self.assertEqual(hevcfix.fix_codecs('CODECS="hvc1.1.6.L153.B0"', fix), 'CODECS="hvc1.1.6.L120.B0"')


class RecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_inference_replaces_only_child(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(core, "DATA", Path(folder)), patch.dict(
                os.environ, EAC_AI_MODEL=str(Path(ai.__file__).parent / "ai" / "yolox_tiny.onnx")):
            vision = SimpleNamespace(recorders={"sentinel":object()})
            recorder = vision.recorders["sentinel"]
            manager = ai.VisionAI(vision)
            task = asyncio.create_task(manager.supervise())
            async def ready():
                async with asyncio.timeout(30):
                    while not manager.detector:
                        await asyncio.sleep(.1)
            def queue():
                manager.pending_since = time.monotonic()
                manager.pending["cam"] = (np.zeros((360,640,3), np.uint8), None, int(time.time()*1000), False)
            manager.runtime["cam"] = dict(inferences=0, counts=dict.fromkeys(ai.LABELS,0), tracks={})
            try:
                await ready()
                first = manager.detector
                child = first.proc
                first.timeout = 0
                queue()
                async with asyncio.timeout(10):
                    while not manager.restarts:
                        await asyncio.sleep(.1)
                await ready()
                self.assertIsNotNone(child.returncode)
                self.assertIsNot(manager.detector, first)
                queue()
                async with asyncio.timeout(10):
                    while not manager.inferences:
                        await asyncio.sleep(.1)
                self.assertIs(recorder, vision.recorders["sentinel"])
                self.assertTrue((core.DATA / 'ai-health.jsonl').exists())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
