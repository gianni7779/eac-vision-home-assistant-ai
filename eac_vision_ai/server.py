"""EAC Vision Home Assistant: ingress UI and EAC Vision LAN protocol."""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import signal
import time
from pathlib import Path
from urllib.parse import quote, urlencode

import aiohttp
from aiohttp import WSMsgType, web

from core import APP_NAME, APP_VERSION, FILE_RE, FFMPEG, HA_REST, HA_WS, GO_API, MAX_CAMERAS, Vision
import controls
import centre
import music
from ai import VisionAI, hw_decode_args
import hevcfix
import ha_live

HERE = Path(__file__).resolve().parent
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
VISION_KEY = web.AppKey("vision", Vision)
HLS_STREAMS: dict[str, str] = {}             # HLS session id -> go2rtc stream
HEVC_FIXES: dict[str, tuple[float, dict | None]] = {}
MSE_CODECS = "hvc1.1.6.L153.B0,avc1.640029,avc1.64002A,avc1.640033,mp4a.40.2"
WEB_SESSION_COOKIE = "eac_vision_web"
WEB_SESSIONS: set[str] = set()


def vision(request: web.Request) -> Vision:
    return request.app[VISION_KEY]


def low_streams(request: web.Request) -> dict:
    """Light ONVIF profile of each camera (found by the AI), empty while the AI starts."""
    return getattr(getattr(vision(request), "ai", None), "low_streams", None) or {}


def ai_of(request: web.Request) -> VisionAI:
    ai = getattr(vision(request), "ai", None)
    if ai is None:
        raise web.HTTPServiceUnavailable(text="AI in avvio")
    return ai


def cid_of(request: web.Request) -> str:
    cid = request.match_info.get("cid") or request.query.get("cam", "")
    if cid not in vision(request).config["cameras"]:
        raise web.HTTPNotFound(text="Telecamera non trovata")
    return cid


@web.middleware
async def ingress_only(request: web.Request, handler):
    ha_ingress = os.environ.get("EAC_DEV") == "1" or request.remote in {"172.30.32.2", "::ffff:172.30.32.2"}
    public = request.path == "/" or request.path.startswith("/web/") or request.path == "/api/login"
    session = request.cookies.get(WEB_SESSION_COOKIE, "")
    if not ha_ingress and not public and session not in WEB_SESSIONS:
        response = web.json_response({"error": "Accesso richiesto"}, status=401)
    elif not ha_ingress and request.path == "/" and session not in WEB_SESSIONS:
        response = web.FileResponse(HERE / "web" / "login.html")
    else:
        response = await handler(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@web.middleware
async def client_auth(request: web.Request, handler):
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    elif request.path == "/eacnvr/info":
        response = await handler(request)
    else:
        key = request.query.get("key", "")
        user = centre.member(getattr(vision(request), "ai", None), key)
        if user:
            request["member"] = user
        if not (secrets.compare_digest(key.encode(), vision(request).client_key.encode()) or
                (user and centre.permits(user, request.path, request.method))):
            response = web.Response(status=403, text="Codice di accesso errato")
        else:
            try:
                response = await handler(request)
            except web.HTTPException as exc:
                response = exc
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    if request.path.startswith("/eacnvr/mp3/"):
        response.headers["Access-Control-Allow-Headers"] += ", X-EAC-Control, X-EAC-Name"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


async def ezviz_list(request: web.Request) -> web.Response:
    v = vision(request)
    await v.controls.refresh_devices(force=request.query.get("force") == "1")
    cams = {}
    for cid, cam in v.config["cameras"].items():
        q = v.controls.quick(cid)
        cams[cid] = {"choice": cam.get("ezviz_device", ""), "device": v.controls.ezviz_device_for(cid),
                     "siren": bool(q["siren"]), "light": bool(q["light"]), "ptz": bool(q["ptz"]),
                     "talk": v.controls.talk_codec(cid) != "", "settings": len(v.controls.entities_for(cid)),
                     "speaker": v.controls.tone_status.get(cid, "")}
    return web.json_response({"devices": v.controls.ezviz_devices(), "cameras": cams})


async def index(_: web.Request) -> web.Response:
    return web.FileResponse(HERE / "web" / "index.html")


async def web_login(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except (TypeError, ValueError):
        body = {}
    key = str(body.get("key", "")).strip()
    if not secrets.compare_digest(key, vision(request).client_key):
        return web.json_response({"error": "Codice di accesso errato"}, status=401)
    token = secrets.token_urlsafe(32)
    WEB_SESSIONS.add(token)
    response = web.json_response({"ok": True})
    response.set_cookie(WEB_SESSION_COOKIE, token, max_age=30 * 24 * 3600,
                        httponly=True, samesite="Lax", path="/")
    return response


async def status(request: web.Request) -> web.Response:
    v = vision(request)
    result = v.status(include_key=True)
    result["views"] = shared_views(v, result.get("views", []))
    return web.json_response(result)


async def refresh(request: web.Request) -> web.Response:
    try:
        await vision(request).refresh_ha(registry=True)
    except Exception as exc:
        raise web.HTTPBadGateway(text=str(exc)) from exc
    v = vision(request)
    result = v.status(include_key=True)
    result["views"] = shared_views(v, result.get("views", []))
    return web.json_response(result)


async def set_camera(request: web.Request) -> web.Response:
    cid = cid_of(request)
    v = vision(request)
    if not any(d["id"] == cid for d in v.discovered):
        raise web.HTTPBadRequest(text="Questa entità non è disponibile nell'integrazione ONVIF")
    body = await request.json()
    cam = v.config["cameras"][cid]
    if "source" in body or "clear_source" in body:
        raise web.HTTPBadRequest(text="Il flusso viene letto dall'integrazione ONVIF di Home Assistant")
    mode = body.get("mode", cam.get("mode", "continuous"))
    if mode not in {"off", "continuous", "motion"}:
        raise web.HTTPBadRequest(text="Modalità di registrazione non valida")
    motion_entity = str(body.get("motion_entity", cam.get("motion_entity", ""))).strip()
    if motion_entity:
        reg = next((e for e in v.registry if e.get("entity_id") == motion_entity and e.get("platform") == "onvif"
                    and motion_entity.startswith("binary_sensor.")), None)
        current = next((e for e in v.registry if e.get("entity_id") == cam["entity_id"]), None)
        if not reg or not current or reg.get("device_id") != current.get("device_id"):
            raise web.HTTPBadRequest(text="Scegli un sensore ONVIF della stessa telecamera")
    if mode == "motion" and not motion_entity:
        raise web.HTTPBadRequest(text="Per registrare al movimento serve un sensore ONVIF")
    if "ezviz_device" in body:
        choice = str(body.get("ezviz_device") or "")
        if choice and choice != "none" and choice not in {d["id"] for d in v.controls.ezviz_devices()}:
            raise web.HTTPBadRequest(text="Dispositivo EZVIZ non trovato")
        cam["ezviz_device"] = choice
    if "name" in body:
        cam["name"] = str(body["name"]).strip()[:80] or cam["name"]
    cam["mode"] = mode
    cam["motion_entity"] = motion_entity
    if "selected" in body:
        selected = v.config["selected"]
        if body["selected"] is True and cid not in selected:
            selected.append(cid)
        elif body["selected"] is False and cid in selected:
            selected.remove(cid)
    v.save()
    return web.json_response(v.public_camera(cid, cam))


async def set_storage(request: web.Request) -> web.Response:
    v = vision(request)
    body = await request.json()
    try:
        v.set_storage(str(body.get("path", "")), int(body.get("retention_days", 7)), int(body.get("max_gb", 0)))
    except (OSError, ValueError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    return web.json_response(v.storage_status())


async def set_recording_protection(request: web.Request) -> web.Response:
    body = await request.json()
    if not isinstance(body.get("protected"), bool):
        raise web.HTTPBadRequest(text="Scelta di protezione non valida")
    try:
        result = vision(request).set_recording_protection(str(body.get("cam", "")),
                                                          str(body.get("day", "")), body["protected"])
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    return web.json_response({"protected_recordings": result})


async def nvr_storage(request: web.Request) -> web.Response:
    """Stato conservazione condiviso con i visori collegati all'NVR."""
    v = vision(request)
    return web.json_response(v.storage_status() | {
        "retention_days": int(v.config.get("retention_days", 3)),
        "protected_recordings": v.config.get("protected_recordings", {}),
    })


async def set_client_key(request: web.Request) -> web.Response:
    body = await request.json()
    try:
        vision(request).set_client_key(str(body.get("key", "")).strip())
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    return web.json_response({"client_key": vision(request).client_key})


async def set_view(request: web.Request) -> web.Response:
    body = await request.json()
    if not isinstance(body.get("show_names"), bool):
        raise web.HTTPBadRequest(text="Scelta della vista non valida")
    v = vision(request)
    v.config["show_names"] = body["show_names"]
    v.save()
    return web.json_response({"show_names": v.config["show_names"]})


async def set_view_order(request: web.Request) -> web.Response:
    v = vision(request)
    order = (await request.json()).get("order")
    selected = v.config["selected"]
    if (not isinstance(order, list) or len(order) != len(selected)
            or any(not isinstance(cid, str) for cid in order)
            or len(set(order)) != len(order) or set(order) != set(selected)):
        raise web.HTTPBadRequest(text="L'ordine deve contenere esattamente le telecamere della vista")
    v.config["selected"] = order
    v.save()
    return web.json_response({"selected_order": order})


async def latest_preview(request: web.Request, cid: str):
    ai = getattr(vision(request), "ai", None)
    if not hasattr(ai, "preview_jpeg"):
        return None
    data = await ai.preview_jpeg(cid)
    if data is None:
        return None
    return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "private, no-store"})


async def preview(request: web.Request) -> web.Response:
    response = await latest_preview(request, cid_of(request))
    if response is None:
        raise web.HTTPServiceUnavailable(headers={"Retry-After": "1", "Cache-Control": "no-store"})
    return response


async def snapshot(request: web.Request) -> web.Response:
    cid = cid_of(request)
    check_video_allowed(vision(request),cid)
    if request.query.get("quick") == "1":
        image = await latest_preview(request, cid)
        if image is not None:
            return image
    v = vision(request)
    entity = v.config["cameras"][cid]["entity_id"]
    if not v.token:
        raise web.HTTPBadGateway(text="Home Assistant non collegato")
    assert v.session
    try:
        async with v.session.get(HA_REST + "/camera_proxy/" + quote(entity, safe=""),
                                 headers={"Authorization": "Bearer " + v.token}) as upstream:
            if upstream.status != 200:
                raise web.HTTPBadGateway(text="Istantanea non disponibile")
            data = await upstream.read()
            if len(data) > 8 * 1024 * 1024:
                raise web.HTTPBadGateway(text="Istantanea troppo grande")
            return web.Response(body=data, content_type=upstream.content_type or "image/jpeg")
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise web.HTTPBadGateway(text="Home Assistant non risponde") from exc


def listening_stream(request: web.Request, cid: str, video: str) -> str:
    if request.query.get("audio") != "1":
        return video
    # Prefer the same microphone as continuous recordings, even for the substream.
    low = low_streams(request).get(cid)
    audio = "ai_" + cid if low == "ai_" + cid and vision(request).recorder_audio_source.get(cid) == low else cid
    return "listen_" + video + "_" + audio


def paused_for_speaker(v,cid):
    return getattr(v,"speaker_pause",{}).get(cid,0)>time.monotonic()


def check_video_allowed(v,cid):
    if paused_for_speaker(v,cid):
        raise web.HTTPServiceUnavailable(text="Verifica audio in corso", headers={"Retry-After":"2"})


async def relay_live(request: web.Request) -> web.WebSocketResponse:
    cid = cid_of(request) if "cid" in request.match_info else request.query.get("src", "")
    v = vision(request)
    check_video_allowed(v,cid)
    if cid not in v.config["cameras"] or cid not in v.sources:
        raise web.HTTPNotFound(text="Stream non configurato")
    if not v.relay or v.relay.returncode is not None:
        raise web.HTTPBadGateway(text="Motore video non disponibile")
    assert v.session
    stream = cid
    if request.query.get("sub") == "1":
        # griglia: profilo ONVIF leggero (quello che usa già l'AI), molto più leggero per TV e Fire TV
        stream = low_streams(request).get(cid) or cid
    stream = listening_stream(request, cid, stream)
    try:
        upstream = await v.session.ws_connect(GO_API.replace("http://", "ws://") + "/api/ws?src=" + quote(stream),
                                               heartbeat=25)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise web.HTTPBadGateway(text="Stream non disponibile") from exc
    client = web.WebSocketResponse(heartbeat=25, max_msg_size=8 * 1024 * 1024)
    try:
        await client.prepare(request)
    except (AssertionError, ConnectionResetError):
        # The app closed the live view before it opened: nothing to relay.
        await upstream.close()
        return client

    last_upstream_data = time.monotonic()

    async def pump(source, target, repair=False):
        nonlocal last_upstream_data
        held = None
        waiting: list[bytes] = []
        async for msg in source:
            if msg.type == WSMsgType.TEXT:
                await asyncio.wait_for(target.send_str(msg.data), timeout=12)
                if source is upstream:
                    last_upstream_data = time.monotonic()
            elif msg.type == WSMsgType.BINARY:
                data = msg.data
                if repair and held is None and b"hvcC" in data[:4096]:
                    held = data  # HEVC init: wait for the first fragment to check its real size
                    continue
                if held is not None:
                    # the size is read from the VPS/SPS/PPS of the first key frame: if this piece does not
                    # carry them, wait a few more pieces; otherwise use the size already known for the stream
                    waiting.append(data)
                    ready = hevcfix.has_parameter_sets(data)
                    if not ready and len(waiting) < 4:
                        continue
                    try:
                        if ready:
                            fix = hevcfix.needed_fix(held, data)
                            HEVC_FIXES[stream] = (time.monotonic() + 600, fix)
                        else:
                            cached = HEVC_FIXES.get(stream)
                            fix = cached[1] if cached else None
                        if fix:
                            held = hevcfix.fix_init(held, fix)
                    except Exception:
                        pass
                    await asyncio.wait_for(target.send_bytes(held), timeout=12)
                    for piece in waiting:
                        await asyncio.wait_for(target.send_bytes(piece), timeout=12)
                    if source is upstream:
                        last_upstream_data = time.monotonic()
                    held, waiting, repair = None, [], False
                    continue
                elif repair and held is None:
                    repair = False
                await asyncio.wait_for(target.send_bytes(data), timeout=12)
                if source is upstream:
                    last_upstream_data = time.monotonic()
            elif msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                break

    async def watchdog():
        # A dead camera/client must not leave a websocket and its buffer alive forever.
        # The browser/app will reconnect this one tile; all other clients stay untouched.
        while True:
            await asyncio.sleep(2)
            if paused_for_speaker(v,cid) or time.monotonic() - last_upstream_data > 12:
                return

    # The init segment carries the size announced by the camera; EZVIZ cameras can
    # announce 2560x1440 and send 1920x1080, which Fire TV/iPhone then refuse or paint green.
    tasks = [asyncio.create_task(pump(client, upstream)), asyncio.create_task(pump(upstream, client, repair=True)),
             asyncio.create_task(watchdog())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(upstream.close(), client.close(), return_exceptions=True)
    return client


async def recording_file(request: web.Request) -> web.FileResponse:
    cid = cid_of(request)
    filename = request.match_info.get("filename") or request.query.get("name", "")
    if not FILE_RE.fullmatch(filename):
        raise web.HTTPBadRequest(text="Nome registrazione non valido")
    v = vision(request)
    root = v.storage_root(require_space=False)
    if not root:
        raise web.HTTPServiceUnavailable(text="Disco/NAS non disponibile")
    path = root / cid / filename
    if not path.is_file() or path.is_symlink():
        raise web.HTTPNotFound(text="Registrazione non trovata")
    if not await asyncio.to_thread(v.playable, cid, path):
        raise web.HTTPNotFound(text="Registrazione ancora in corso")
    # Correggi prima la timeline: anche il convertitore H.264 deve ricevere
    # fotogrammi con timestamp riproducibili.
    compatible = await v.mp4_compat.compatible_path(path)
    # conversione H.264 a richiesta per i dispositivi che non decodificano il codec della camera
    conv = request.query.get("conv", "")
    if conv.isdigit():
        converted = await v.mp4_convert.converted_path(compatible, int(conv))
        if converted is not None:
            return web.FileResponse(converted, headers={"Content-Type": "video/mp4", "Accept-Ranges": "bytes"})
    return web.FileResponse(compatible, headers={"Content-Type": "video/mp4", "Accept-Ranges": "bytes"})


async def recordings(request: web.Request) -> web.Response:
    cid = cid_of(request)
    day = request.query.get("day", "")
    if day and not DAY_RE.fullmatch(day):
        raise web.HTTPBadRequest(text="Giorno non valido")
    return web.json_response(await asyncio.to_thread(vision(request).segments, cid, day))


async def recording_noise(request: web.Request) -> web.Response:
    cid = cid_of(request)
    day = request.query.get("day", "")
    if not DAY_RE.fullmatch(day):
        raise web.HTTPBadRequest(text="Giorno non valido")
    return web.json_response(vision(request).noise.day(cid, day))


async def recording_days(request: web.Request) -> web.Response:
    return web.json_response(await asyncio.to_thread(vision(request).days, cid_of(request)))


async def nvr_info(request: web.Request) -> web.Response:
    v = vision(request)
    return web.json_response({"app": "EAC Vision NVR", "name": APP_NAME, "port": 8767, "version": APP_VERSION, "hls": True,
                              "latency": int(v.config.get("latency", 0) or 0),
                              "latency_needed": v.manual_latency_in_use()})


HEVC_PROBES = {}


async def hevc_fix(v: Vision, stream: str) -> dict | None:
    """Real HEVC parameter sets of a camera whose SDP announces another size
    (EZVIZ: 2560x1440 announced, 1920x1080 sent). Checked once every 10 min."""
    cached = HEVC_FIXES.get(stream)
    if cached and time.monotonic() < cached[0]:
        return cached[1]
    fix, ttl = None, 60
    assert v.session
    try:
        async with v.session.ws_connect(GO_API.replace("http://", "ws://") + "/api/ws?src=" + quote(stream),
                                        timeout=aiohttp.ClientWSTimeout(ws_close=2)) as ws:
            await ws.send_json({"type": "mse", "value": MSE_CODECS})
            parts: list[bytes] = []
            async with asyncio.timeout(8):
                async for msg in ws:
                    if msg.type == WSMsgType.BINARY:
                        parts.append(msg.data)
                        if len(parts) == 2:
                            break
                    elif msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                        break
            if len(parts) == 2:
                fix, ttl = hevcfix.needed_fix(parts[0], parts[1]), 600
    except Exception:  # the repair must never stop the live video
        pass
    HEVC_FIXES[stream] = (time.monotonic() + ttl, fix)
    return fix


def rewrite_hls_playlist(source: str, key: str) -> str:
    suffix = "&key=" + quote(key, safe="")
    source = re.sub(r'URI="([^"]+\?[^\"]+)"', lambda match: 'URI="' + match.group(1) + suffix + '"', source)
    return re.sub(r'(?m)^([^#\r\n][^\r\n]*\?[^\r\n]+)$', lambda match: match.group(1) + suffix, source)


async def hls(request: web.Request) -> web.Response:
    v = vision(request)
    if not v.relay or v.relay.returncode is not None:
        raise web.HTTPBadGateway(text="Motore video non disponibile")
    asset = request.match_info.get("asset", "")
    if asset:
        if asset not in {"playlist.m3u8", "segment.ts", "init.mp4", "segment.m4s"}:
            raise web.HTTPNotFound()
        session_id = request.query.get("id", "")
        if not re.fullmatch(r"[A-Za-z0-9]{8}", session_id):
            raise web.HTTPBadRequest(text="Sessione HLS non valida")
        previous = HLS_STREAMS.get(session_id, "")
        if previous:
            check_video_allowed(v,previous.removeprefix("ai_"))
        query = {"id": session_id}
        if asset.startswith("segment") and request.query.get("n", "").isdigit():
            query["n"] = request.query["n"]
        upstream_path = "/api/hls/" + asset + "?" + urlencode(query)
    else:
        cid = request.query.get("src", "")
        check_video_allowed(v,cid)
        if cid not in v.sources:
            raise web.HTTPNotFound(text="Telecamera non trovata")
        quality = request.query.get("quality", "main")
        if quality == "sub":
            stream = ai_of(request).low_streams.get(cid)
            if not stream:
                raise web.HTTPNotFound(text="Profilo ONVIF leggero non disponibile")
        elif quality == "main":
            stream = cid
        else:
            raise web.HTTPBadRequest(text="Profilo video non valido")
        mode = request.query.get("mode", "mp4")
        if mode not in {"mp4", "ts"}:
            raise web.HTTPBadRequest(text="Formato HLS non valido")
        upstream_path = "/api/stream.m3u8?" + urlencode({"src": listening_stream(request, cid, stream)}) + ("&mp4" if mode == "mp4" else "")
    assert v.session
    fix = None
    if asset == "init.mp4":
        cached = HEVC_FIXES.get(HLS_STREAMS.get(session_id, ""))
        fix = cached[1] if cached else None
    elif not asset and mode == "mp4":
        # Fetch the playlist concurrently with codec discovery on cold starts.
        probe = HEVC_PROBES.get(stream)
        if probe is None:
            probe = asyncio.create_task(hevc_fix(v, stream))
            HEVC_PROBES[stream] = probe
            probe.add_done_callback(lambda _: HEVC_PROBES.pop(stream, None))
    attempts = 3 if asset.startswith("segment.") else 1
    for attempt in range(attempts):
        try:
            async with v.session.get(GO_API + upstream_path) as upstream:
                if upstream.status == 200:
                    data = await upstream.read()
                    if len(data) > 16 * 1024 * 1024:
                        raise web.HTTPBadGateway(text="Risposta HLS troppo grande")
                    if not asset and mode == "mp4":
                        fix = await asyncio.shield(probe)
                    if fix and asset == "init.mp4":
                        try:
                            data = hevcfix.fix_init(data, fix)
                        except Exception:
                            pass
                    if not asset or asset.endswith(".m3u8"):
                        text = data.decode("utf-8")
                        if fix:
                            text = hevcfix.fix_codecs(text, fix)
                        if not asset:
                            for session in re.findall(r"id=([A-Za-z0-9]{8})", text):
                                HLS_STREAMS[session] = stream
                            while len(HLS_STREAMS) > 200:
                                HLS_STREAMS.pop(next(iter(HLS_STREAMS)))
                        data = rewrite_hls_playlist(text, request.query.get("key",v.client_key)).encode("utf-8")
                    return web.Response(body=data, headers={"Content-Type": upstream.headers.get("Content-Type", "application/octet-stream")})
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if attempt + 1 == attempts:
                raise web.HTTPBadGateway(text="HLS non raggiungibile") from exc
        if attempt + 1 < attempts:
            await asyncio.sleep(0.3)
    raise web.HTTPBadGateway(text="HLS non disponibile")


async def nvr_cameras(request: web.Request) -> web.Response:
    v = vision(request)
    await v.controls.refresh_devices()
    asyncio.create_task(v.controls.probe_all([cid for cid, _ in v.configured()]))
    low = low_streams(request)
    cams = [{"id": cid, "name": cam.get("name", cid), "sub": cid in low, "snapshot": True,
             # go2rtc decodes the source to MJPEG, so Fire TV can keep every small tile live even
             # when the camera's main stream is HEVC and the TV has run out of HEVC decoder slots.
             "mjpeg": cid in v.sources,
             "convert": False, "recorded": cam.get("mode") != "off" and bool(v.storage_root(require_space=False)),
             "recording": v.writing_video(cid),
             "online": v.camera_online(cid, cam),
             "recordedAudio": v.recorded_audio(cid), **v.controls.camera_flags(cid)}
            for cid, cam in v.configured()]
    return web.json_response({"name": APP_NAME, "cams": cams, "mosaic": False})


class TileRelay:
    """One encoder per camera and output format. Slow screens skip stale frames."""
    def __init__(self, v, cid, height, fps, light):
        self.v, self.cid = v, cid
        self.height, self.fps, self.light = height, fps, light
        self.clients = set()
        self.task = asyncio.create_task(self.run())

    def source(self):
        if self.light:
            low = getattr(getattr(self.v, "ai", None), "low_streams", {})
            return low.get(self.cid) or self.cid
        return self.cid

    def send(self, part):
        for q in self.clients:
            if q.full():
                q.get_nowait()
            q.put_nowait(part)

    async def run(self):
        hw = bool(hw_decode_args())
        failed_low = None
        retry_at = 0
        try:
            while self.clients and self.cid in self.v.sources and not paused_for_speaker(self.v,self.cid):
                preferred = self.source()
                stream = self.cid if preferred == failed_low and time.monotonic() < retry_at else preferred
                try:
                    await self.encode(stream, hw, preferred, retry_at if stream != preferred else None)
                except (OSError, TimeoutError, EOFError):
                    if hw:
                        hw = False
                    elif stream != self.cid:
                        failed_low, retry_at = stream, time.monotonic() + 60
                    else:
                        return
        finally:
            self.send(None)

    async def encode(self, stream, hw, preferred, deadline):
        rtsp = f"rtsp://127.0.0.1:18554/{quote(stream, safe='')}?video"
        proc = await asyncio.create_subprocess_exec(
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-threads", "1",
            *hw_decode_args(hw), "-rtsp_transport", "tcp", "-i", rtsp,
            "-an", "-filter_threads", "1", "-vf",
            f"fps={self.fps},scale=-2:{self.height}:flags=bilinear",
            "-threads:v", "1", "-q:v", "5", "-f", "mjpeg", "pipe:1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            buf = bytearray()
            while self.source() == preferred and not paused_for_speaker(self.v,self.cid) and (deadline is None or time.monotonic() < deadline):
                chunk = await asyncio.wait_for(proc.stdout.read(65536), 9)
                if not chunk:
                    raise EOFError
                buf.extend(chunk)
                while True:
                    start = buf.find(b"\xff\xd8")
                    if start < 0:
                        del buf[:-1]
                        break
                    end = buf.find(b"\xff\xd9", start + 2)
                    if end < 0:
                        if len(buf) > 4 * 1024**2:
                            raise EOFError
                        break
                    frame = bytes(buf[start:end+2])
                    del buf[:end+2]
                    self.send(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                              + str(len(frame)).encode("ascii") + b"\r\n\r\n" + frame + b"\r\n")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.communicate()


async def nvr_mjpeg(request: web.Request) -> web.StreamResponse:
    v = vision(request)
    cid = request.query.get("cam", "")
    check_video_allowed(v,cid)
    if cid not in v.sources:
        raise web.HTTPNotFound(text="Telecamera non trovata")
    height = request.query.get("h", "")
    height_i = max(240, min(720, int(height))) if height.isdigit() else 360
    fps = request.query.get("fps", "")
    fps_i = max(3, min(10, int(fps))) if fps.isdigit() else 5
    light = height_i <= 360 or request.query.get("sub") == "1"
    key = cid, height_i, fps_i, light
    if not hasattr(v, "tile_relays"):
        v.tile_relays = {}
    relay = v.tile_relays.get(key)
    if relay is None or relay.task.done():
        relay = v.tile_relays[key] = TileRelay(v, *key)
    q = asyncio.Queue(maxsize=1)
    relay.clients.add(q)
    try:
        response = web.StreamResponse(headers={
            # Echo Show e alcuni browser non mostrano una sequenza JPEG grezza
            # dichiarata come image/jpeg: vogliono il framing MJPEG completo.
            "Content-Type": "multipart/x-mixed-replace; boundary=frame",
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "Connection": "close",
        })
        await response.prepare(request)
        while request.transport is not None and not request.transport.is_closing():
            try:
                part = await asyncio.wait_for(q.get(), 2)
            except TimeoutError:
                if relay.task.done():
                    break
                continue
            if part is None:
                break
            await asyncio.wait_for(response.write(part), 8)
    except (ConnectionError, TimeoutError):
        pass
    finally:
        relay.clients.discard(q)
        if not relay.clients:
            if v.tile_relays.get(key) is relay:
                del v.tile_relays[key]
            relay.task.cancel()
            await asyncio.gather(relay.task, return_exceptions=True)
    return response


def primary_camera_order(v, selected):
    """Puts the user's gate camera in the large first slot on every client."""
    preferred = next(
        (cid for cid in selected
         if str(v.config.get("cameras", {}).get(cid, {}).get("name", "")).strip().casefold() == "cancello grande"
         or str(v.config.get("cameras", {}).get(cid, {}).get("name", "")).strip().casefold().startswith("cancello grande ")),
        None,
    )
    if not preferred:
        return selected
    return [preferred] + [cid for cid in selected if cid != preferred]


def shared_views(v, configured_views=None):
    """Restituisce la vista principale prima delle viste personalizzate.

    Con sette telecamere 7+1 significa una camera grande, sei miniature
    aggiuntive e l’ottavo riquadro vuoto in basso a destra della L8.
    """
    available = {cid for cid, _ in v.configured()}
    selected = [cid for cid in v.config["selected"] if cid in available][:MAX_CAMERAS]
    selected = primary_camera_order(v, selected)
    if len(selected) in (7, 8):
        layout, slots = "L8", [*selected] if len(selected) == 8 else [*selected, None]
    else:
        layout = "L4" if len(selected) <= 4 else "L9" if len(selected) <= 9 else "L16"
        slots = selected
    custom = []
    for view in (configured_views if configured_views is not None else v.config.get("views", [])):
        if view.get("id") == "principale":
            continue
        view_layout = view.get("layout")
        view_slots = [cid if cid in available else None for cid in view.get("slots", [])]
        if view_layout in VIEW_LAYOUTS and any(view_slots):
            custom.append({"id": view["id"], "name": view["name"], "layout": view_layout, "slots": view_slots})
    primary = {"id": "principale", "name": "Principale 7+1" if len(selected) in (7, 8) else "Principale",
               "layout": layout, "slots": slots}
    return [primary] + custom if len(selected) in (7, 8) else custom + [primary]


async def nvr_views(request: web.Request) -> web.Response:
    v = vision(request)
    return web.json_response(shared_views(v))


VIEW_LAYOUTS = {"L1": 1, "L2": 2, "L4": 4, "L6": 6, "L7": 7, "L8": 8, "L9": 9, "L10": 10, "L13": 13, "L16": 16}


async def set_views(request: web.Request) -> web.Response:
    """Viste multicamera condivise da tutte le app: [{id, name, layout, slots}]."""
    v = vision(request)
    body = await request.json()
    views = body.get("views") if isinstance(body, dict) else None
    if not isinstance(views, list) or len(views) > 20:
        raise web.HTTPBadRequest(text="Elenco viste non valido")
    clean = []
    for view in views:
        if not isinstance(view, dict):
            raise web.HTTPBadRequest(text="Vista non valida")
        vid = str(view.get("id", "")).strip()[:40]
        name = str(view.get("name", "")).strip()[:40]
        layout = str(view.get("layout", ""))
        slots = view.get("slots")
        bad_slots = not isinstance(slots, list) or any(
            s is not None and (not isinstance(s, str) or s not in v.config["cameras"]) for s in slots)
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", vid) or not name or layout not in VIEW_LAYOUTS
                or bad_slots or len(slots) != VIEW_LAYOUTS[layout]):
            raise web.HTTPBadRequest(text="Vista non valida: " + (name or vid))
        clean.append({"id": vid, "name": name, "layout": layout, "slots": slots})
    v.config["views"] = clean
    v.save()
    return web.json_response({"views": clean})


async def nvr_view_order(request: web.Request) -> web.Response:
    """Le app spostano le telecamere nella vista condivisa: {id, slots}, con le stesse telecamere di prima."""
    v = vision(request)
    body = await request.json()
    vid, slots = (body.get("id"), body.get("slots")) if isinstance(body, dict) else (None, None)
    if not isinstance(vid, str) or not isinstance(slots, list) or any(s is not None and not isinstance(s, str) for s in slots):
        raise web.HTTPBadRequest(text="Ordine non valido")
    ids = [s for s in slots if s is not None]
    if vid == "principale":
        chosen = [cid for cid in v.config["selected"] if cid in v.config["cameras"]][:MAX_CAMERAS]
        is_seven_plus_one = len(chosen) == 7 and len(ids) == 8 and len(set(ids)) == 7 and set(ids) == set(chosen)
        if is_seven_plus_one:
            ordered = []
            for cid in ids:
                if cid not in ordered:
                    ordered.append(cid)
            v.config["selected"] = ordered + [cid for cid in v.config["selected"] if cid not in ordered]
        elif sorted(ids) != sorted(chosen):
            raise web.HTTPBadRequest(text="Ordine non valido")
        else:
            v.config["selected"] = ids + [cid for cid in v.config["selected"] if cid not in ids]
    else:
        view = next((x for x in v.config.get("views", []) if x.get("id") == vid), None)
        if view is None:
            raise web.HTTPNotFound(text="Vista non trovata")
        current = [cid if cid in v.config["cameras"] else None for cid in view.get("slots", [])]
        if len(slots) != len(current) or sorted(ids) != sorted(c for c in current if c is not None):
            raise web.HTTPBadRequest(text="Ordine non valido")
        view["slots"] = slots
    v.save()
    return web.json_response({"ok": True})


async def nvr_days(request: web.Request) -> web.Response:
    return web.json_response(vision(request).days(cid_of(request)))


async def nvr_segments(request: web.Request) -> web.Response:
    return await recordings(request)


async def nvr_recent(request: web.Request) -> web.Response:
    cid = cid_of(request)
    items = vision(request).segments(cid)
    if not items:
        raise web.HTTPNotFound(text="Nessuna registrazione completata")
    item = items[-1]
    return web.json_response({"url": item["url"], "start": item["start"], "dur": item["dur"]})


async def nvr_state(request: web.Request) -> web.Response:
    try:
        rev = int(request.query.get("rev", "0"))
        wait = int(request.query.get("wait", "0"))
    except ValueError:
        raise web.HTTPBadRequest(text="Parametri AI non validi")
    return web.json_response(await ai_of(request).wait_state(rev, wait))


async def ai_set(request: web.Request) -> web.Response:
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("Impostazioni AI non valide")
        if request.path.startswith("/eacnvr/") and "zone" in body:
            raise web.HTTPForbidden(text="Disegna o modifica la zona dal pannello del server")
        return web.json_response(ai_of(request).set(body))
    except (TypeError, ValueError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc


async def ai_events(request: web.Request) -> web.Response:
    try:
        before = int(request.query.get("before", "0"))
        limit = int(request.query.get("limit", "60"))
        if "after_seq" in request.query:
            cursor = int(request.query["after_seq"])
            if not 0 <= cursor < 2**63:
                raise ValueError("Cursore non valido")
            return web.json_response(ai_of(request).alert_page(cursor, limit, request.query.get("companion", "")), headers={"Cache-Control": "no-store"})
    except ValueError:
        raise web.HTTPBadRequest(text="Filtro eventi non valido")
    cam, label = request.query.get("cam", ""), request.query.get("label", "")
    if label and label not in {"persona", "veicolo", "animale"}:
        raise web.HTTPBadRequest(text="Tipo di evento non valido")
    zones = request.query.get("scope") == "zones"
    if "day" in request.query:
        try:
            detector = ai_of(request)
            items = await asyncio.to_thread(detector.day_events, request.query["day"], cam, label)
            return web.json_response([e for e in items if detector.zone_event(e)] if zones else items)
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc
    return web.json_response(ai_of(request).events(cam, label, before, limit, zones=zones))


async def ai_image(request: web.Request) -> web.FileResponse:
    path = ai_of(request).image(request.match_info.get("event_id") or request.query.get("id", ""))
    if not path:
        raise web.HTTPNotFound(text="Istantanea non trovata")
    return web.FileResponse(path, headers={"Content-Type": "image/jpeg"})


async def notify_settings(request: web.Request) -> web.Response:
    detector = ai_of(request)
    try:
        if request.method == "POST":
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Impostazioni notifiche non valide")
            await detector.set_notify(body)
        return web.json_response({"targets": await detector.notify_targets(), "labels": ["persona", "animale", "veicolo"],
                                  "subscriptions": detector.config["notify"]})
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
        raise web.HTTPBadGateway(text="Dispositivi Home Assistant non disponibili") from exc


async def notify_test(request: web.Request) -> web.Response:
    detector = ai_of(request)
    try:
        body = await request.json()
        target = str(body.get("target", ""))
        await detector.send_notify(target, "EAC Vision · prova", "Le notifiche sono collegate correttamente.")
        return web.json_response({"sent": True})
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
        raise web.HTTPBadGateway(text="Notifica di prova non inviata") from exc


def make_ingress(v: Vision) -> web.Application:
    app = web.Application(middlewares=[ingress_only])
    app[VISION_KEY] = v
    if not hasattr(v, "controls"):
        v.controls = controls.Controls(v, HA_REST, HA_WS, GO_API)
    app.router.add_get("/", index)
    app.router.add_static("/web", HERE / "web", show_index=False)
    app.router.add_post("/api/login", web_login)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/refresh", refresh)
    app.router.add_post("/api/cameras/{cid}", set_camera)
    app.router.add_get("/api/ezviz", ezviz_list)
    music.register(app, v.controls)
    centre.register(app, ai_of)
    controls.add_routes(app, lambda r: vision(r).controls, cid_of, prefix="/api/cam")
    app.router.add_post("/api/storage", set_storage)
    app.router.add_post("/api/recordings/protection", set_recording_protection)
    app.router.add_post("/api/client-key", set_client_key)
    app.router.add_post("/api/view", set_view)
    app.router.add_post("/api/view/order", set_view_order)
    app.router.add_post("/api/views", set_views)
    app.router.add_get("/api/snapshot/{cid}", snapshot)
    app.router.add_get("/api/preview/{cid}", preview)
    app.router.add_get("/api/live/{cid}", relay_live)
    app.router.add_get("/api/mjpeg", nvr_mjpeg)
    app.router.add_get("/api/recordings/{cid}", recordings)
    app.router.add_get("/api/noise/{cid}", recording_noise)
    app.router.add_get("/api/days/{cid}", recording_days)
    app.router.add_get("/api/recording/{cid}/{filename}", recording_file)
    app.router.add_get("/api/ai/state", nvr_state)
    app.router.add_post("/api/ai/config", ai_set)
    app.router.add_get("/api/ai/events", ai_events)
    app.router.add_get("/api/ai/event/{event_id}.jpg", ai_image)
    app.router.add_get("/api/ai/notify", notify_settings)
    app.router.add_post("/api/ai/notify", notify_settings)
    app.router.add_post("/api/ai/notify-test", notify_test)
    return app


def make_lan(v: Vision) -> web.Application:
    app = web.Application(middlewares=[client_auth])
    app[VISION_KEY] = v
    if not hasattr(v, "controls"):
        v.controls = controls.Controls(v, HA_REST, HA_WS, GO_API)
    music.register(app, v.controls, lan=True)
    centre.register(app, ai_of, lan=True)
    app.router.add_get("/eacnvr/info", nvr_info)
    app.router.add_get("/eacnvr/cameras", nvr_cameras)
    app.router.add_get("/eacnvr/views", nvr_views)
    app.router.add_post("/eacnvr/view/order", nvr_view_order)
    app.router.add_get("/eacnvr/live", relay_live)
    app.router.add_get("/eacnvr/mjpeg", nvr_mjpeg)
    app.router.add_get("/eacnvr/hls.m3u8", hls)
    app.router.add_get("/eacnvr/hls/{asset}", hls)
    app.router.add_get("/eacnvr/snapshot", snapshot)
    app.router.add_get("/eacnvr/preview.jpg", preview)
    app.router.add_get("/eacnvr/days", nvr_days)
    app.router.add_get("/eacnvr/segments", nvr_segments)
    app.router.add_get("/eacnvr/storage", nvr_storage)
    app.router.add_post("/eacnvr/recordings/protection", set_recording_protection)
    app.router.add_get("/eacnvr/noise", recording_noise)
    app.router.add_get("/eacnvr/recent", nvr_recent)
    app.router.add_get("/eacnvr/file", recording_file)
    app.router.add_get("/eacnvr/state", nvr_state)
    app.router.add_post("/eacnvr/ai/config", ai_set)
    app.router.add_get("/eacnvr/events", ai_events)
    app.router.add_get("/eacnvr/event.jpg", ai_image)
    app.router.add_get("/eacnvr/notify", notify_settings)
    app.router.add_post("/eacnvr/notify", notify_settings)
    app.router.add_post("/eacnvr/notify-test", notify_test)
    controls.add_routes(app, lambda r: vision(r).controls, cid_of)
    app.router.add_route("OPTIONS", "/{path:.*}", nvr_info)
    return app


async def main() -> None:
    v = Vision()
    await v.start()
    v.ai = VisionAI(v)
    await v.ai.start()
    ingress_runner = web.AppRunner(make_ingress(v), access_log=None)
    lan_runner = web.AppRunner(make_lan(v), access_log=None)
    await ingress_runner.setup()
    await lan_runner.setup()
    # Match the sirens even when no viewer has opened the camera controls yet.
    v.tasks.append(asyncio.create_task(v.controls.refresh_devices()))
    sharing = None
    try:
        await web.TCPSite(ingress_runner, "0.0.0.0", 8099).start()
        await web.TCPSite(lan_runner, "0.0.0.0", 8767).start()
        sharing = await ha_live.start(v)
        stopper = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stopper.set)
            except NotImplementedError:
                pass
        print("EAC Vision Home Assistant avviato: ingress 8099, client locali 8767", flush=True)
        await stopper.wait()
    finally:
        await v.controls.music.close(None)
        tasks = [r.task for r in getattr(v, "tile_relays", {}).values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for stop in list(v.controls.voices.values()):
            stop.set()
        v.controls.stop_tones()
        await asyncio.gather(*(task for _, task in list(v.controls.tones.values())), return_exceptions=True)
        if sharing is not None:
            await sharing.cleanup()
        await v.ai.stop()
        await v.stop()
        await lan_runner.cleanup()
        await ingress_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
