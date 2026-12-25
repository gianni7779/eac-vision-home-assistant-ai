"""Manual web playback. No playlist, persisted tracks or connection to alarm sources."""
from __future__ import annotations

import asyncio
import io
import os
import secrets
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from aiohttp import web

import ezspeaker
import music_cloud
from controls import speaker_source


LIMIT = 25 * 1024 * 1024
BLOCK = 768 * 1024
MAX_SECONDS = 900
FRAME = .064
# A complete ADTS frame of digital silence, AAC-LC mono 16 kHz, 1024 samples.
QUIET = bytes.fromhex("fff16040017ffc01182007")
SETUP = 16.
LEAD = .256


class GroupClock:
    """One epoch for the whole track, including any secondary speaker routes."""
    def __init__(self, names, stop, timeout=SETUP):
        self.pending = set(names)
        self.stop = stop
        self.lock = threading.Lock()
        self.limit = time.monotonic() + timeout
        self.start = 0.
        self.first = {}
        self.skipped = {}

    def arrive(self, name):
        with self.lock:
            if name not in self.pending or self.stop.is_set():
                return False
            self.pending.remove(name)
            now = time.monotonic()
            if self.start or now >= self.limit:
                return False
            if not self.pending:
                self.start = now + LEAD
            return True

    def epoch(self):
        with self.lock:
            if not self.start and time.monotonic() >= self.limit:
                self.start = self.limit + LEAD
            return self.start

    def mark(self, name, stamp):
        with self.lock:
            self.first.setdefault(name, stamp)

    def spread(self):
        with self.lock:
            if len(self.first) > 1:
                return round((max(self.first.values())-min(self.first.values()))*1000, 1)

    def stream(self, name, write, frames, quiet, notify, period=FRAME, renew=None):
        # A silent AAC frame keeps an already-open intercom alive. In particular,
        # never leave the camera in an empty call if cancellation races with START.
        write(quiet)
        if not self.arrive(name):
            return ("stopped" if self.stop.is_set() else "late"), ""
        notify("Pronta")
        while not self.stop.is_set():
            epoch = self.epoch()
            now = time.monotonic()
            if epoch and now + period*1.5 >= epoch:
                break
            if self.stop.wait(period):
                return "stopped", ""
            write(quiet)
        index = 0
        lost = 0
        while index < len(frames) and not self.stop.is_set():
            if renew:
                renew()
            target = epoch + index * period
            if self.stop.wait(max(0., target - time.monotonic())):
                break
            stamp = time.monotonic()
            # Recover the common position after a stalled write, without sending
            # a burst of old samples or permanently shifting this speaker's clock.
            due = min(len(frames), max(index, int((stamp-epoch + .002) / period)))
            lost += due-index
            if due == len(frames):
                break
            write(frames[due])
            if index == 0:
                self.mark(name, stamp)
                notify("Invio in corso")
            index = due+1
        if self.stop.is_set():
            return "stopped", ""
        self.stop.wait(max(0., epoch + len(frames)*period + .25 - time.monotonic()))
        if lost:
            with self.lock:
                self.skipped[name] = lost
            return "gaps", ""
        return "sent", ""


async def encode(file, stopped):
    """Decode only local MP3 bytes. Share one bounded AAC-LC encoding across cameras."""
    from pyezvizapi.streaming.local.hcnetsdk.talk import iter_hcnetsdk_talk_aac_frames
    file.seek(0)
    proc = await asyncio.create_subprocess_exec(
        os.environ.get("EAC_FFMPEG", "/usr/bin/ffmpeg"), "-nostdin", "-v", "error",
        "-protocol_whitelist", "pipe", "-threads", "1", "-f", "mp3", "-i", "pipe:0",
        "-map", "0:a:0", "-map_metadata", "-1", "-vn", "-t", str(MAX_SECONDS+2),
        "-ac", "1", "-ar", "16000", "-threads", "1", "-c:a", "aac",
        "-profile:a", "aac_low", "-b:a", "32k", "-f", "adts", "pipe:1",
        stdin=file, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    reader = asyncio.create_task(proc.communicate())
    abort = asyncio.create_task(stopped.wait())
    try:
        await asyncio.wait((reader, abort), timeout=55, return_when=asyncio.FIRST_COMPLETED)
        if stopped.is_set():
            return ()
        if not reader.done():
            raise ValueError("Preparazione troppo lenta. Prova con un MP3 più breve.")
        data, _ = reader.result()
        if proc.returncode or not data:
            raise ValueError("MP3 non leggibile. Scegli un altro file.")
        frames = tuple(iter_hcnetsdk_talk_aac_frames(io.BytesIO(data)))
        if not frames or len(frames) * FRAME > MAX_SECONDS + .2:
            raise ValueError("Scegli un MP3 di durata massima 15 minuti.")
        return frames
    finally:
        abort.cancel()
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await asyncio.gather(reader, abort, return_exceptions=True)


class Player:
    def __init__(self, controls):
        self.c = controls
        self.job = ""
        self.phase = "idle"
        self.message = ""
        self.channels = {}
        self.file = self.task = self.expiry = None
        self.size = self.received = self.duration = self.started = 0
        self.stopped = asyncio.Event()
        self.gate = threading.Event()
        self.clock = None
        self.allow_cloud = False
        self.cloud_lock = asyncio.Lock()

    @property
    def active(self):
        return self.phase in {"upload", "encoding", "playing", "stopping"}

    def alarm(self):
        c = self.c
        def on(key):
            return c.v.states.get(key, {}).get("state") == "on"
        return bool(c.tones or on("script.eac_vision_sirene") or
                    any(on(c.quick(cid)["siren"]) for cid, _ in c.v.configured()))

    def status(self):
        epoch = self.clock.epoch() if self.phase == "playing" and self.clock else 0
        elapsed = max(0., time.monotonic()-epoch) if epoch else 0
        message = self.message
        if self.phase == "playing":
            message = "Invio sincronizzato" if elapsed else "Sincronizzazione degli altoparlanti…"
        return dict(id=self.job, active=self.active, phase=self.phase, message=message,
                    spread_ms=self.clock.spread() if self.clock else None,
                    received=self.received, size=self.size, duration=self.duration,
                    elapsed=min(self.duration, elapsed), cameras=list(self.channels.values()))

    def release(self):
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        if self.file is not None:
            self.file.close()
            self.file = None

    def reserve(self, size, allow_cloud=False):
        if self.active:
            raise web.HTTPConflict(text="È già in corso una riproduzione.")
        if self.alarm() or self.c.audio_test or self.c.voices:
            raise web.HTTPConflict(text="Attendi la fine dell’allarme, della prova o della chiamata.")
        if type(size) is not int or not 1 <= size <= LIMIT:
            raise web.HTTPBadRequest(text="Scegli un MP3 fino a 25 MB.")
        if type(allow_cloud) is not bool:
            raise web.HTTPBadRequest(text="Scelta cloud non valida.")
        self.allow_cloud = allow_cloud
        self.file = tempfile.TemporaryFile(mode="w+b")
        self.job = secrets.token_hex(16)
        self.phase, self.message = "upload", "Caricamento…"
        self.channels = {}
        self.clock = None
        self.size = size
        self.received = self.duration = self.started = 0
        self.stopped, self.gate = asyncio.Event(), threading.Event()
        self.expiry = asyncio.get_running_loop().call_later(180, self.stop, "Caricamento scaduto.")

    def check(self, job):
        if not job or job != self.job or self.phase != "upload":
            raise web.HTTPConflict(text="Caricamento non più attivo.")

    def append(self, job, offset, data):
        self.check(job)
        if (offset != str(self.received) or not 0 < len(data) <= BLOCK or
                self.received + len(data) > self.size):
            raise web.HTTPBadRequest(text="Parte del file mancante o ripetuta.")
        self.file.write(data)
        self.received += len(data)

    def play(self, job):
        self.check(job)
        if self.received != self.size:
            raise web.HTTPConflict(text="Caricamento incompleto.")
        if self.alarm():
            self.stop("Priorità all’antifurto.")
            raise web.HTTPConflict(text=self.message)
        self.expiry.cancel()
        self.phase, self.message = "encoding", "Preparazione audio…"
        self.task = asyncio.create_task(self.run())

    def stop(self, reason="Riproduzione fermata."):
        if not self.active or self.stopped.is_set():
            return
        self.stopped.set()
        self.gate.set()
        self.message = reason
        if self.phase == "upload":
            self.release()
            self.phase = "stopped"
        else:
            self.phase = "stopping"

    async def close(self, app):
        self.stop()
        if self.task:
            await asyncio.gather(self.task, return_exceptions=True)

    async def run(self):
        try:
            frames = await encode(self.file, self.stopped)
            self.release()
            if self.stopped.is_set():
                return
            if not self.c.devices:
                await asyncio.wait_for(self.c.refresh_devices(), 8)
            if self.alarm() or self.stopped.is_set():
                self.stop("Priorità all’antifurto.")
                return
            cams = self.c.v.configured()
            if not cams:
                raise ValueError("Nessuna telecamera configurata.")
            self.channels = {cid: {"name": str(cam.get("name") or cid), "state":"Connessione…"}
                             for cid, cam in cams}
            self.duration = len(frames)*FRAME
            self.phase, self.message = "playing", "Sincronizzazione degli altoparlanti…"
            self.clock = GroupClock(self.channels, self.gate)
            pool = ThreadPoolExecutor(max_workers=len(cams), thread_name_prefix="mp3")
            try:
                await asyncio.gather(*(self.send(cid, frames, pool) for cid in self.channels))
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            delivered = sum(r["state"].startswith("Invio completato") for r in self.channels.values())
            if not self.stopped.is_set():
                self.phase = "done" if delivered else "error"
                self.message = f"Invio completato su {delivered} di {len(cams)} telecamere."
        except ValueError as exc:
            self.phase = "error"
            self.message = str(exc) if type(exc) is ValueError and str(exc).startswith(
                ("Scegli ", "MP3 ", "Preparazione ", "Nessuna ")) else "File MP3 non valido."
        except Exception:
            self.phase, self.message = "error", "Riproduzione non riuscita."
        finally:
            self.release()
            if self.stopped.is_set():
                self.phase = "stopped"
            self.started = 0

    async def send(self, cid, frames, pool):
        c, row = self.c, self.channels[cid]
        if cid in c.voices or cid in c.audio_test:
            row["state"] = "Altoparlante occupato"
            self.clock.arrive(cid)
            return
        c.voices[cid] = self.gate
        try:
            async with c.audio_lock.setdefault(cid, asyncio.Lock()):
                if self.gate.is_set() or self.alarm():
                    row["state"] = "Fermata"
                    return
                local = c.local_voice(cid)
                if local:
                    loop = asyncio.get_running_loop()
                    def sending(state="Invio in corso"):
                        loop.call_soon_threadsafe(row.update, {"state":state})
                    def group_send(write):
                        return self.clock.stream(cid, write, frames, QUIET, sending)
                    outcome, reason = await loop.run_in_executor(pool, partial(
                        ezspeaker.transmit, *local, frames, self.gate,
                        self.clock.limit + self.duration + 5, on_first=sending, group_send=group_send))
                    if outcome != "unopened":
                        row["route"] = "LAN"
                        row["state"] = {"sent": "Invio completato", "stopped": "Fermata",
                                        "late":"Fuori tempo", "gaps":"Invio completato con salti"}.get(
                            outcome, "Invio interrotto")
                        return
                # Only a refusal before the first write can use another channel.
                if self.gate.is_set():
                    return
                try:
                    async with asyncio.timeout(min(8., max(.1,self.clock.limit-time.monotonic()))):
                        codec = await c.probe_talk(cid)
                except TimeoutError:
                    codec = ""
                dest = c.talk_dest.get(cid)
                if not codec or dest not in ("speaker_"+cid, "speaker_sub_"+cid, "speaker_isapi_"+cid):
                    if local and "(33/0)" in reason:
                        row["detail"] = "La camera ha rifiutato la chiamata locale (33/0)."
                    if local and self.allow_cloud and not self.alarm() and not self.gate.is_set():
                        row.update(route="EZVIZ", state="Collegamento cloud…")
                        async with self.cloud_lock:
                            host = music_cloud.account_origin(c._cloud_base()[1])
                            token = await c.cloud_session()
                        if self.gate.is_set() or self.alarm() or c.local_voice(cid) != local:
                            row["state"] = "Fermata"
                            return
                        outcome, detail = await loop.run_in_executor(pool, partial(
                            music_cloud.transmit, host, token, local[1], cid, frames, QUIET, self.clock, sending))
                        row["state"] = {"sent":"Invio completato", "gaps":"Invio completato con salti",
                                        "late":"Fuori tempo", "stopped":"Fermata"}.get(
                                            outcome, detail or "Cloud non disponibile")
                        return
                    row["state"] = "Canale audio non disponibile"
                    return
                if self.gate.is_set() or self.alarm():
                    return
                row["route"] = "ISAPI" if dest.startswith("speaker_isapi_") else "ONVIF"
                await self.relay_track(cid, dest, codec, frames)
        except Exception:
            row["state"] = "Canale audio non disponibile"
        finally:
            self.clock.arrive(cid)
            if c.voices.get(cid) is self.gate:
                c.voices.pop(cid, None)
            if self.gate.is_set() and row["state"] != "Invio completato":
                row["state"] = "Fermata"

    async def relay_track(self, cid, dest, codec, frames):
        """Pace a one-shot, loopback-only FFmpeg source on the same timeline as LAN."""
        row, c = self.channels[cid], self.c
        route = "/" + secrets.token_hex(18) + "/track.aac"
        used = False
        complete = False
        lost = 0
        ended = asyncio.Event()
        ready = False

        async def feed(request):
            nonlocal used, complete, lost
            if used or self.gate.is_set() or request.remote != "127.0.0.1":
                raise web.HTTPGone()
            used = True
            response = web.StreamResponse(headers={"Content-Type":"audio/aac","Cache-Control":"no-store"})
            try:
                await response.prepare(request)
                # Bootstrap the demuxer without placing any of the track in its input buffer.
                await response.write(QUIET*4)
                while not self.gate.is_set():
                    start = self.clock.epoch()
                    if start and time.monotonic() + FRAME*1.5 >= start:
                        break
                    await response.write(QUIET)
                    await asyncio.sleep(FRAME)
                if not ready or self.gate.is_set():
                    return response
                index = 0
                while index < len(frames) and not self.gate.is_set():
                    await asyncio.sleep(max(0, start+index*FRAME-time.monotonic()))
                    if self.gate.is_set():
                        return response
                    stamp = time.monotonic()
                    due = max(index, int((stamp-start+.002)/FRAME))
                    if due >= len(frames):
                        return response
                    lost += due-index
                    await response.write(frames[due])
                    if not index:
                        self.clock.mark(cid, stamp)
                        row["state"] = "Invio in corso"
                    index = due+1
                if not self.gate.is_set():
                    await response.write(QUIET*2)
                    complete = True
            except (OSError, ConnectionError):
                pass
            finally:
                ended.set()
            return response

        app = web.Application()
        app.router.add_get(route, feed, allow_head=False)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=.2)
        await runner.setup()
        try:
            await web.TCPSite(runner,"127.0.0.1",0).start()
            src = speaker_source(f"http://127.0.0.1:{runner.addresses[0][1]}{route}", codec)
            if self.gate.is_set():
                return
            row["state"] = "Verifica invio…"
            try:
                await c._speaker_command(dest, src.replace("#input=file#", "#input=eac_sync#"))
                packets = 0
                progress = time.monotonic()
                while not self.gate.is_set() and not ended.is_set():
                    try:
                        await asyncio.wait_for(self.stopped.wait(), .35 if not ready else .7)
                        break
                    except TimeoutError:
                        pass
                    current = await c._speaker_packets(dest)
                    if current > packets and used:
                        packets, progress = current, time.monotonic()
                        if not ready:
                            ready = self.clock.arrive(cid)
                            if not ready:
                                break
                            row["state"] = "Pronta"
                    if time.monotonic()-progress > 4 or (not ready and time.monotonic() > self.clock.limit):
                        break
                if complete and packets and not self.gate.is_set():
                    try:
                        await asyncio.wait_for(self.stopped.wait(), .35)
                    except TimeoutError:
                        pass
                    row["state"] = "Invio completato con salti" if lost else "Invio completato"
                else:
                    row["state"] = "Invio interrotto" if ready else "Invio non confermato"
            finally:
                await c._speaker_command(dest, "")
        finally:
            await runner.cleanup()


def register(app, controls):
    player = controls.music = Player(controls)

    async def handle(request):
        action = request.match_info.get("action")
        if request.method == "POST":
            if request.headers.get("X-EAC-Control") != "mp3":
                raise web.HTTPForbidden(text="Usa il pannello MP3.")
            job = request.headers.get("X-EAC-Job", "")
            if action == "begin":
                try:
                    body = await request.json()
                    size = body.get("size")
                except (ValueError, TypeError, AttributeError):
                    raise web.HTTPBadRequest(text="File non valido.") from None
                player.reserve(size, body.get("cloud",False))
            elif action == "data":
                player.check(job)
                if request.content_type != "audio/mpeg" or request.headers.get("Content-Encoding"):
                    raise web.HTTPUnsupportedMediaType(text="Seleziona un MP3.")
                player.append(job, request.query.get("offset"), await request.read())
            elif action == "play":
                player.play(job)
            elif action == "stop" and job == player.job:
                player.stop()
        return web.json_response(player.status())

    app.router.add_get("/api/mp3/status", handle)
    app.router.add_post("/api/mp3/{action:begin|data|play|stop}", handle)
    app.on_shutdown.append(player.close)
