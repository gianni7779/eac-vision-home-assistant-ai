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
from pathlib import Path

from aiohttp import web

import ezspeaker
from controls import speaker_source


LIMIT = 25 * 1024 * 1024
BLOCK = 768 * 1024
MAX_SECONDS = 900
FRAME = .064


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
        elapsed = (time.monotonic()-self.started if self.started else 0)
        return dict(id=self.job, active=self.active, phase=self.phase, message=self.message,
                    received=self.received, size=self.size, duration=self.duration,
                    elapsed=min(self.duration, elapsed), cameras=list(self.channels.values()))

    def release(self):
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        if self.file is not None:
            self.file.close()
            self.file = None

    def reserve(self, size):
        if self.active:
            raise web.HTTPConflict(text="È già in corso una riproduzione.")
        if self.alarm() or self.c.audio_test or self.c.voices:
            raise web.HTTPConflict(text="Attendi la fine dell’allarme, della prova o della chiamata.")
        if type(size) is not int or not 1 <= size <= LIMIT:
            raise web.HTTPBadRequest(text="Scegli un MP3 fino a 25 MB.")
        self.file = tempfile.TemporaryFile(mode="w+b")
        self.job = secrets.token_hex(16)
        self.phase, self.message = "upload", "Caricamento…"
        self.channels = {}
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
            self.phase, self.message = "playing", "Invio alle telecamere"
            # Only the transcoded stream is needed by the dedicated ONVIF player.
            with tempfile.TemporaryDirectory(prefix="eac-music-") as directory:
                path = Path(directory)/"track.aac"
                await asyncio.to_thread(path.write_bytes, b"".join(frames))
                self.started = time.monotonic()
                # Never occupy the default executor for the length of a song.
                pool = ThreadPoolExecutor(max_workers=len(cams), thread_name_prefix="mp3")
                try:
                    await asyncio.gather(*(self.send(cid, frames, path, pool) for cid in self.channels))
                finally:
                    pool.shutdown(wait=False, cancel_futures=True)
            delivered = sum(r["state"] == "Invio completato" for r in self.channels.values())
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

    async def send(self, cid, frames, path, pool):
        c, row = self.c, self.channels[cid]
        if cid in c.voices or cid in c.audio_test:
            row["state"] = "Altoparlante occupato"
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
                    def sending():
                        loop.call_soon_threadsafe(row.update, {"state":"Invio in corso"})
                    outcome, _ = await loop.run_in_executor(pool, partial(
                        ezspeaker.transmit, *local, frames, self.gate,
                        self.started + self.duration + 12, on_first=sending))
                    if outcome != "unopened":
                        row["state"] = {"sent": "Invio completato", "stopped": "Fermata"}.get(
                            outcome, "Invio interrotto")
                        return
                # Only a refusal before the first write can use another channel.
                if self.gate.is_set():
                    return
                codec = await c.probe_talk(cid)
                dest = c.talk_dest.get(cid)
                if not codec or dest not in ("speaker_"+cid, "speaker_sub_"+cid):
                    row["state"] = "Canale audio non disponibile"
                    return
                if self.gate.is_set() or self.alarm():
                    return
                try:
                    await c._speaker_command(dest, speaker_source(str(path), codec))
                    row["state"] = "Verifica invio…"
                    end = time.monotonic() + self.duration
                    packets = 0
                    while not self.gate.is_set() and time.monotonic() < end:
                        try:
                            await asyncio.wait_for(self.stopped.wait(), min(
                                2 if packets else .5, max(0, end-time.monotonic())))
                            break
                        except TimeoutError:
                            pass
                        if self.gate.is_set():
                            break
                        current = await c._speaker_packets(dest)
                        if current > packets:
                            row["state"] = "Invio in corso"
                            packets = current
                        elif time.monotonic() < end-2 and time.monotonic() > end-self.duration+4:
                            row["state"] = "Invio interrotto"
                            return
                    if not self.gate.is_set():
                        row["state"] = "Invio completato" if packets else "Invio non confermato"
                finally:
                    await c._speaker_command(dest, "")
        except Exception:
            row["state"] = "Canale audio non disponibile"
        finally:
            if c.voices.get(cid) is self.gate:
                c.voices.pop(cid, None)
            if self.gate.is_set() and row["state"] != "Invio completato":
                row["state"] = "Fermata"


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
                    size = (await request.json()).get("size")
                except (ValueError, TypeError, AttributeError):
                    raise web.HTTPBadRequest(text="File non valido.") from None
                player.reserve(size)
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
