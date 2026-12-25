import asyncio
import os
import sys
import time
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

sys.path.insert(0, os.environ.get("EAC_AI_APP_DIR", str(Path(__file__).resolve().parents[1] / "eac_vision_ai")))
import controls
import ezspeaker


class GroupAlarm(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        names = [str(n) for n in range(7)]
        self.targets = ["siren.cam_" + n for n in names]
        self.script = "script.eac_vision_sirene"
        self.zones = "input_boolean.eac_vision_solo_zone_ai"
        self.states = {self.script: {"state": "on", "context": {"id": "test"}}, self.zones: {"state": "on"}}
        self.c = controls.Controls(SimpleNamespace(states=self.states,
            configured=lambda: [(n,{}) for n in names]), "", "", "")
        self.c.local_voice = lambda cid: (cid, "serial")
        self.c.quick = lambda cid: {"siren": self.targets[int(cid)]}
        self.c._ack_group = AsyncMock()
        self.run = int(time.time()*1000)

    def event(self, action="avvia"):
        return {"context": {"id": "test"}, "data": {"run": self.run, "command": action,
                "targets": self.targets, "sweep": self.targets[:3]}}

    def test_waveforms(self):
        pair = controls.alarm_wave(60)[44:]
        sweep = controls.alarm_wave(60, True)[44:]
        self.assertEqual(len(sweep), 60*16000)
        self.assertEqual(pair, controls.alarm_wave(3)[44:]*20)
        self.assertEqual(sweep, sweep[:16000]*60)
        self.assertNotEqual(pair, sweep)
        self.assertEqual(sweep[14080:16000], bytes(1920))
        self.assertNotEqual(sweep[:14080], bytes(14080))

    def test_stop_during_handshake_sends_no_alarm_or_empty_call(self):
        gate = threading.Event()
        with patch.object(ezspeaker,"lan_client") as make:
            session = make.return_value.open_talk.return_value
            channel = session.__enter__.return_value
            session.__enter__.side_effect = lambda: gate.set() or channel
            result, _ = ezspeaker.transmit("cam","serial",[b"alarm"],gate,time.monotonic()+2)
            self.assertEqual(result,"stopped")
            channel.send_audio.assert_called_once_with(bytes.fromhex("fff16040017ffc01182007"))
            session.__exit__.assert_called_once()

    async def test_check_is_silent_and_does_not_arm(self):
        c = self.c
        with patch.object(c, "start_tone") as start, patch.object(c, "call") as service:
            c.alarm_event(self.event("verifica"))
            await c.group_ack
            c._ack_group.assert_awaited_once_with(self.run, self.targets, True, [])
            self.assertFalse(c.group_run)
            start.assert_not_called()
            service.assert_not_called()

    async def test_three_integrated_four_original_no_overlap(self):
        c = self.c
        native, lan = self.targets[:3], self.targets[3:]
        for entity in native:
            self.states[entity] = {"state":"off"}
        event = self.event("verifica")
        event["data"].update(native=native, sweep=[])
        with patch.object(c, "start_tone") as start, patch.object(c, "call") as call:
            c.alarm_event(event)
            await c.group_ack
            c._ack_group.assert_awaited_once_with(self.run, lan, True, native)
            start.assert_not_called()
            call.assert_not_called()
            c._ack_group.reset_mock()
            event["data"]["command"] = "antifurto"
            def accepted(cid, group):
                self.assertFalse(group[0])
                c.tones[cid] = (threading.Event(), None)
                group[2].set()
            start.side_effect = accepted
            c.alarm_event(event)
            for entity in native:
                c.siren_change(entity, "off", "on")
            await c.group_ack
            self.assertEqual([x.args[0] for x in start.call_args_list], ["3","4","5","6"])
            c._ack_group.assert_awaited_once_with(self.run, lan, False, native)
            c.stop_tones()

    async def test_context_expiry_duplicate_and_stop_priority(self):
        c = self.c
        with patch.object(c,"start_tone") as start:
            c.alarm_event(dict(self.event(),context={"id":"other"}))
            c.alarm_event({})
            self.run -= 6000
            c.alarm_event(self.event())
            self.run += 6000
            self.states[self.zones]["state"] = "off"
            c.alarm_event(self.event("antifurto"))
            c.alarm_event(self.event("ferma"))
            c.alarm_event(self.event())
            start.assert_not_called()
            c.speaker_stop_at = -10
            c.alarm_event(self.event())
            c.alarm_event(self.event())
            self.assertEqual(start.call_count,7)
            c.stop_tones()
            c.siren_change(self.targets[1], "off", "on")
            self.assertEqual(start.call_count,7)

    async def test_stop_before_first_frame_never_opens_audio(self):
        c = self.c
        with patch.object(ezspeaker,"transmit") as transmit:
            c.alarm_event(self.event())
            tasks = [task for _,task in c.tones.values()]
            c.stop_tones()
            await asyncio.wait_for(asyncio.gather(*tasks),1)
            transmit.assert_not_called()
            self.assertFalse(c.group_run or c.tones or c.alarm_aac)

    async def test_profiles_deadline_fallback_and_disarm(self):
        c = self.c
        observed = {}
        def send(src, serial, frames, gate, deadline, *, retry, on_first):
            observed[src] = (frames, deadline)
            if src == "6":
                return "unopened", "busy"
            on_first()
            gate.wait(2)
            return "stopped", "ok"
        with patch.object(ezspeaker,"alarm_frames",side_effect=lambda n,s: [s]), \
                patch.object(ezspeaker,"transmit",side_effect=send), patch.object(c,"probe_talk") as probe:
            c.alarm_event(self.event("antifurto"))
            tasks = [task for _,task in c.tones.values()]
            await asyncio.wait_for(c.group_ack,1.8)
            c._ack_group.assert_awaited_once_with(self.run,self.targets[:-1],False,[])
            self.assertEqual([observed[str(i)][0] for i in range(7)], [[True]]*3+[[False]]*4)
            self.assertEqual(len(set(x[1] for x in observed.values())),1)
            self.assertLessEqual(observed["0"][1]-time.monotonic(),60)
            c.siren_change(self.targets[6],"off","on")
            self.assertNotIn("6",c.tones)
            c.alarm_state(self.zones,"off")
            await asyncio.wait_for(asyncio.gather(*tasks),1)
            self.assertFalse(c.group_run or c.tones or c.alarm_aac)
            probe.assert_not_called()
