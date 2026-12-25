"""Read-only live feeds for HA Core. This listener has no published host port."""
from __future__ import annotations

import asyncio
import base64
import os
import re
import secrets
import socket
import time
from pathlib import Path

from aiohttp import web

import core

PORT = 18098
ID = re.compile(r"cam_[0-9a-f]{12}")
MAX_READERS = 4


def share_path(cid: str) -> Path:
    if not ID.fullmatch(cid):
        raise ValueError("ID telecamera non valido")
    return core.DATA / "ha-live" / cid


def provision(cid: str) -> str:
    """Only invoked locally by an operator. Never return the secret via HTTP."""
    path = share_path(cid)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(secrets.token_hex(32))
    key = path.read_text("ascii")
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise ValueError("Condivisione non valida")
    return key


def authorized(cid, header):
    try:
        key = share_path(cid).read_text("ascii")
        if not re.fullmatch("[a-f0-9]{64}", key):
            return False
        expected = b"Basic " + base64.b64encode((cid + ":" + key).encode("ascii"))
        return secrets.compare_digest(header.encode("ascii"), expected)
    except (OSError, ValueError):
        return False


def live_args(cid, secondary=False):
    if not ID.fullmatch(cid):
        raise ValueError("ID telecamera non valido")
    # Use the same AAC feed as the recorder. Never request a microphone track
    # or open a third RTSP session to the physical device.
    name = "listen_" + cid + "_" + ("ai_" if secondary else "") + cid
    return [core.FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-rtsp_transport", "tcp", "-allowed_media_types", "video+audio",
            "-analyzeduration", "700000", "-probesize", "512000",
            "-i", core.GO_RTSP + "/" + name + "?video&audio=aac",
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-muxdelay", "0",
            "-muxpreload", "0", "-f", "mpegts", "pipe:1"]


def active(v, cid):
    return (cid in v.sources and cid in v.config["cameras"]
            and v.speaker_pause.get(cid, 0) <= time.monotonic()
            and v.relay is not None and v.relay.returncode is None)


async def close_reader(proc):
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.communicate()


def make_app(v, core_address):
    counts = {}

    async def serve(request):
        # Trust only the actual peer on the private Supervisor network.
        # Neither the LAN nor other add-ons can request the video.
        if request.remote != core_address or request.query_string:
            raise web.HTTPForbidden()
        cid = request.match_info["cid"]
        header = request.headers.get("Authorization", "")
        if not authorized(cid, header):
            raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="EAC Live"'})
        if not active(v, cid):
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "2"})
        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
        if request.path.endswith("/preview.jpg"):
            for _ in range(4):
                frame = await v.ai.preview_jpeg(cid)
                if frame:
                    return web.Response(body=frame, content_type="image/jpeg", headers=headers)
                await asyncio.sleep(.15)
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "1"})
        if counts.get(cid, 0) >= MAX_READERS:
            raise web.HTTPTooManyRequests(headers={"Retry-After": "2"})
        counts[cid] = counts.get(cid, 0) + 1
        proc = None
        response = web.StreamResponse(headers={**headers, "Content-Type": "video/mp2t",
                                                "Accept-Ranges": "none"})
        try:
            secondary = (v.recorder_audio_source.get(cid) == "ai_" + cid
                         and v.ai.low_streams.get(cid) == "ai_" + cid)
            proc = await asyncio.create_subprocess_exec(
                *live_args(cid, secondary), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=65536)
            verify = time.monotonic() + 5
            while active(v, cid):
                chunk = await asyncio.wait_for(proc.stdout.read(65536), 9)
                if not chunk:
                    break
                if time.monotonic() >= verify:
                    if not authorized(cid, header):
                        break
                    verify = time.monotonic() + 5
                if not response.prepared:
                    await response.prepare(request)
                await asyncio.wait_for(response.write(chunk), 5)
        except (OSError, TimeoutError, ConnectionError):
            pass
        finally:
            counts[cid] -= 1
            if proc is not None:
                await asyncio.shield(close_reader(proc))
        if not response.prepared:
            raise web.HTTPBadGateway()
        return response

    app = web.Application()
    for resource in ("live.ts", "preview.jpg"):
        app.router.add_get("/camera/{cid}/" + resource, serve, allow_head=False)
    return app


async def start(v):
    if not v.token or os.environ.get("EAC_DEV") == "1":
        return None
    runner = None
    try:
        async with asyncio.timeout(4):
            loop = asyncio.get_running_loop()
            addr = await loop.run_in_executor(None, socket.gethostbyname, socket.gethostname())
            peer = await loop.run_in_executor(None, socket.gethostbyname, "homeassistant")
            if peer != "172.30.32.1" or not addr.startswith("172.30.") or addr == peer:
                return None
            runner = web.AppRunner(make_app(v, peer), access_log=None, shutdown_timeout=2)
            await runner.setup()
            await web.TCPSite(runner, addr, PORT).start()
            return runner
    except (OSError, TimeoutError, RuntimeError):
        if runner is not None:
            await runner.cleanup()
        print("Uscita interna HA non disponibile. Registrazione indipendente.", flush=True)
        return None
