"""Comandi delle telecamere tramite Home Assistant (integrazioni EZVIZ e ONVIF).

Per ogni telecamera ONVIF registrata l'app cerca in Home Assistant:
- le entità dello stesso dispositivo ONVIF (interruttori, pulsanti, selettori);
- il dispositivo EZVIZ della stessa telecamera (account EZVIZ collegato in HA), trovato
  per dispositivo condiviso, MAC, numero di serie o nome, oppure scelto a mano nel pannello.

Da queste entità nascono:
- i tasti rapidi delle app: sirena (siren.*), faretto (light.* o interruttore "flashlight"),
  PTZ (pulsanti ptz_up/down/left/right) e parla (canale audio di ritorno in go2rtc);
- la pagina "Impostazioni" di ogni telecamera: tutti gli interruttori, selettori, numeri e
  pulsanti di HA (segui il movimento, luce di stato, infrarossi, privacy, sensibilità...).
"""
from __future__ import annotations

import asyncio
import io
import math
import struct
import wave
import json
import os
import uuid
import re
import tempfile
import threading
import ezspeaker
import time
from pathlib import Path
from urllib.parse import quote, urlsplit, unquote
from ipaddress import ip_address
from xml.etree import ElementTree as ET

import aiohttp
from aiohttp import web

SETTING_DOMAINS = ("switch", "light", "siren", "select", "number", "button")
PTZ_DIRS = ("up", "down", "left", "right")
FLASH_KEYS = {"flashlight", "light", "white_light", "floodlight", "spotlight", "alarm_light"}
MAX_TALK_BYTES = 3 * 1024 * 1024
WS_TIMEOUT = 15
HA_CONFIG = Path(os.environ.get("EAC_HA_CONFIG", "/homeassistant"))
# Stesse intestazioni del client EZVIZ usato da Home Assistant (pyezvizapi 1.0)
FEATURE_CODE = "1fc28fa018178a1cd1c091b13b2f9f02"
EZ_HEADERS = {"featureCode": FEATURE_CODE, "clientType": "3", "osVersion": "", "clientVersion": "", "netType": "WIFI",
              "customno": "1000001", "ssid": "", "clientNo": "web_site", "appId": "ys7", "language": "en_GB",
              "lang": "en", "User-Agent": "okhttp/3.12.1"}
CLOUD_SESSION_SECONDS = 1800    # la sessione del cloud EZVIZ si tiene mezz'ora, poi la si rinnova


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _mac(value: str) -> str:
    v = re.sub(r"[^0-9a-f]", "", (value or "").lower())
    return v if len(v) == 12 else ""


def alarm_wave(seconds: int, sweep: bool = False) -> bytes:
    """Mono alarm for the camera speaker, bounded even if HA or the network drops."""
    if seconds not in (3, 60):
        raise ValueError("Durata sirena non valida")
    # Two alternating tones inside the passband of a narrowband speech codec.
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        block = bytearray()
        if sweep:
            # One rising/falling cycle with a short gap, inside the voice passband.
            phase = 0.
            for i in range(8000):
                hz = 650 + 1050 * max(0., 1 - abs(i - 3520) / 3520)
                phase += math.tau * hz / 8000
                envelope = max(0., min(1., i / 80, (7039 - i) / 80))
                block.extend(struct.pack("<h", int(22000 * envelope * math.sin(phase))))
        else:
            for hz in (820, 1180):
                for i in range(4000):
                    envelope = min(1., i / 80, (3999 - i) / 80)
                    block.extend(struct.pack("<h", int(22000 * envelope * math.sin(math.tau * hz * i / 8000))))
        wav.writeframes(bytes(block) * seconds)
    return data.getvalue()


def speaker_source(path: str, codec: str) -> str:
    # Preset defined in relay_config. Keep the 8 kHz RTP payload at 20 ms
    # regardless of the incoming voice file's format and sample rate.
    return "ffmpeg:" + path + "#input=file#audio=" + ("eac_pcmu" if codec == "pcmu" else codec)


def whistle_fields(value, depth=0) -> dict:
    """Extract only the numeric, channel-specific values, never the cloud response."""
    if depth > 5:
        return {}
    if isinstance(value, dict):
        if str(value.get("channel", 1)) not in ("0", "1"):
            return {}
        fields = {}
        for key in ("volume", "duration", "status"):
            if re.fullmatch(r"[0-9]{1,4}", str(value.get(key, ""))):
                fields[key] = int(value[key])
        if "volume" in fields or ("duration" in fields and "status" in fields):
            return fields
        value = [item for k, item in value.items() if k != "meta"]
    if isinstance(value, list):
        for item in value[:32]:
            fields = whistle_fields(item, depth+1)
            if fields:
                return fields
    return {}


def output_fields(root) -> dict:
    # ONVIF levels are device-specific, not necessarily a percentage.
    result = {}
    for cfg in root.findall(".//{*}GetAudioOutputConfigurationsResponse/{*}Configurations"):
        level = (cfg.findtext("{*}OutputLevel") or "").strip()
        direction = (cfg.findtext("{*}SendPrimacy") or "").strip().rsplit("/", 1)[-1]
        if re.fullmatch(r"-?[0-9]{1,5}", level):
            result["level"] = int(level)
        if direction in ("Client", "Server", "Auto"):
            result["direction"] = direction
        if result:
            break
    return result


async def read_output_level(source: str, *, change: tuple[int, int] | None = None) -> dict:
    """Read the configured device. A write requires a separate explicit request and a verified range."""
    from xml.sax.saxutils import escape
    try:
        uri = urlsplit(source)
        if uri.scheme != "onvif" or not uri.hostname or not uri.username:
            return {}
        ip = ip_address(uri.hostname)
        if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            return {}
        port = uri.port or 80
        host = f"[{ip}]" if ip.version == 6 else str(ip)
        base = f"http://{host}:{port}"
        auth = aiohttp.DigestAuthMiddleware(unquote(uri.username), unquote(uri.password or ""))
        async with asyncio.timeout(10 if change else 6), aiohttp.ClientSession(middlewares=(auth,), trust_env=False) as session:
            async def read(path, ns, action, param=""):
                ns = "http://www.onvif.org/ver10/" + ns + "/wsdl"
                payload = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:m="' + ns +
                           '"><s:Body><m:' + action + '>' + param + '</m:' + action + '></s:Body></s:Envelope>')
                mime = 'application/soap+xml; charset=utf-8; action="' + ns + '/' + action + '"'
                async with session.post(base+path, data=payload.encode(), headers={"Content-Type": mime},
                                        allow_redirects=False) as r:
                    if r.status != 200:
                        return None
                    buf = bytearray()
                    async for block in r.content.iter_chunked(8192):
                        buf.extend(block)
                        if len(buf)>131072:
                            return None
                    if b"<!DOCTYPE" in buf.upper() or b"\x00" in buf:
                        return None
                    return ET.fromstring(buf)
            caps = await read("/onvif/device_service", "device", "GetCapabilities", "<m:Category>Media</m:Category>")
            if caps is None:
                return {}
            # Never follow a service URL to another host or send credentials there.
            media = urlsplit(caps.findtext(".//{*}Media/{*}XAddr") or "")
            if (media.scheme != "http" or media.hostname != uri.hostname or (media.port or 80) != port
                    or media.username is not None or not re.fullmatch(r"/onvif/[a-zA-Z0-9_/-]+", media.path)):
                return {}
            result = await read(media.path, "media", "GetAudioOutputConfigurations")
            info = output_fields(result) if result is not None else {}
            if "level" not in info:
                return info
            configs = result.findall(".//{*}GetAudioOutputConfigurationsResponse/{*}Configurations")
            if len(configs) != 1 or not configs[0].get("token"):
                return info
            cfg = configs[0]
            param = "<m:ConfigurationToken>" + escape(cfg.get("token")) + "</m:ConfigurationToken>"
            try:
                opts = await read(media.path, "media", "GetAudioOutputConfigurationOptions", param)
                if opts is None or opts.find(".//{*}OutputLevelRange") is None:
                    opts = await read(media.path, "media", "GetAudioOutputConfigurationOptions")
                rng = opts.find(".//{*}OutputLevelRange") if opts is not None else None
                if rng is None:
                    return info
                low = int(rng.findtext("{*}Min") or "")
                high = int(rng.findtext("{*}Max") or "")
            except (TypeError, ValueError, ET.ParseError, aiohttp.ClientError):
                return info
            if not -99999 <= low <= info["level"] <= high <= 99999:
                return info
            info.update(min=low, max=high)
            if change is None:
                return info
            previous, level = change
            if (previous != info["level"] or low == high or not low <= level <= high
                    or type(level) is not int or type(previous) is not int or level == previous):
                return info
            field = cfg.find("{*}OutputLevel")
            if field is None or not cfg.findtext("{*}OutputToken"):
                return info
            # Keep name, token, output, primacy and all device extensions untouched.
            cfg.tag = "{http://www.onvif.org/ver10/media/wsdl}Configuration"
            cfg.tail = None
            field.text = str(level)
            param = ET.tostring(cfg, encoding="unicode") + "<m:ForcePersistence>true</m:ForcePersistence>"
            ack = await read(media.path, "media", "SetAudioOutputConfiguration", param)
            if ack is None or ack.find(".//{*}SetAudioOutputConfigurationResponse") is None:
                return info
            fresh = await read(media.path, "media", "GetAudioOutputConfigurations")
            if fresh is None:
                return {}
            again = fresh.findall(".//{*}GetAudioOutputConfigurationsResponse/{*}Configurations")
            if len(again)!=1 or again[0].get("token") != cfg.get("token"):
                return {}
            verified = output_fields(fresh)
            verified.update(min=low, max=high, confirmed=verified.get("level")==level)
            return verified
    except (TimeoutError, aiohttp.ClientError, ET.ParseError, ValueError, UnicodeError, LookupError):
        return {}


class SpeakerRejected(Exception):
    """The relay explicitly rejected the stream before accepting audio."""


class Controls:
    def __init__(self, vision, ha_rest: str, ha_ws: str, go_api: str):
        self.v = vision
        self.ha_rest = ha_rest
        self.ha_ws = ha_ws
        self.go_api = go_api
        self.devices: dict[str, dict] = {}
        self.devices_at = 0.0
        self._lock = asyncio.Lock()
        self._ptz: dict[str, asyncio.Task] = {}
        self._ptz_locks: dict[str, asyncio.Lock] = {}
        self.group_commands = asyncio.Lock()
        self.music = None
        self._siren_restore: dict[str, list] = {}
        self.last_siren: dict[str, str] = {}
        self.audio_test = {}
        self.voices = {}
        self.alarm_aac = {}
        self.prepare_alarm = asyncio.Lock()
        self.speaker_reason = {}
        self.speaker_alts = {}
        self.last_lan = {}
        self.audio_lock = {}
        self._talk: dict[str, float] = {}
        self.talk_dest: dict[str, str] = {}
        self.extra_probe: dict[str, tuple[float, str]] = {}
        self.probing: dict[str, asyncio.Lock] = {}
        self.tones: dict[str, tuple[asyncio.Event, asyncio.Task]] = {}
        self.tone_status: dict[str, str] = {}
        self.whistle_cache: dict[str, tuple[float, dict]] = {}
        self.speaker_stop_at = -10.0
        self.group_run = 0
        self.group_started = 0
        self.group_ack = None
        self.group_auto = False
        self.group_entities = set()
        self._talk_cache: dict[str, tuple[float, str]] = {}
        self._cloud: tuple[float, dict | None] = (0.0, None)
        self._cloud_session: tuple[float, str] = (0.0, "")
        self._cloud_moving: dict[str, tuple[str, str]] = {}
        self._cloud_stop: dict[str, asyncio.Task] = {}
        self.last_ptz: dict[str, str] = {}
        # Guardia audio: alcune EZVIZ (es. H8c appena installate) mandano solo silenzio digitale
        # finché non vengono riavviate. Qui si misura e si ripara da soli.
        self.audio_guard: dict[str, dict] = {}
        self._guard_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ account EZVIZ di Home Assistant (PTZ diretto)
    def ezviz_cloud(self) -> dict | None:
        """Accesso EZVIZ salvato dall'integrazione di Home Assistant (sola lettura): indirizzo del cloud, sessione
        e token di rinnovo. La sessione salvata scade in fretta; il token di rinnovo serve a ottenerne una nuova."""
        path = HA_CONFIG / ".storage" / "core.config_entries"
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        if self._cloud[0] == mtime:
            return self._cloud[1]
        found = None
        try:
            entries = json.loads(path.read_text(encoding="utf-8")).get("data", {}).get("entries", [])
            for entry in entries:
                data = entry.get("data") if isinstance(entry, dict) else None
                if entry.get("domain") == "ezviz" and isinstance(data, dict) and data.get("session_id") and data.get("url"):
                    found = {"url": str(data["url"]), "session": str(data.get("session_id") or ""),
                             "refresh": str(data.get("rf_session_id") or "")}
                    break
        except (OSError, ValueError, AttributeError):
            found = None
        self._cloud = (mtime, found)
        return found

    def ezviz_serial_for(self, cid: str) -> str:
        did = self.ezviz_device_for(cid)
        return self._ezviz_serial(self.devices.get(did, {})) if did else ""

    def _cloud_base(self) -> tuple[str, str]:
        tok = self.ezviz_cloud()
        if not tok or not self.v.session:
            raise RuntimeError("account EZVIZ non letto")
        return tok, tok["url"] if "://" in tok["url"] else "https://" + tok["url"]

    async def cloud_session(self, force: bool = False) -> str:
        """Sessione valida per il cloud EZVIZ: col token di rinnovo salvato da Home Assistant se ne ottiene una
        nuova, come fa l'integrazione a ogni avvio (la sessione salvata lì è già scaduta)."""
        if not force and self._cloud_session[1] and time.monotonic() - self._cloud_session[0] < CLOUD_SESSION_SECONDS:
            return self._cloud_session[1]
        tok, base = self._cloud_base()
        if not tok["refresh"]:
            raise RuntimeError("account EZVIZ senza token di rinnovo")
        async with self.v.session.put(base + "/v3/apigateway/login",
                                      data={"refreshSessionId": tok["refresh"], "featureCode": FEATURE_CODE},
                                      headers=dict(EZ_HEADERS, sessionId=tok["session"]),
                                      timeout=aiohttp.ClientTimeout(total=10)) as r:
            body = await r.json(content_type=None)
        meta, info = (body.get("meta", {}), body.get("sessionInfo") or {}) if isinstance(body, dict) else ({}, {})
        session = str(info.get("sessionId") or "") if str(meta.get("code", "")) == "200" else ""
        if not session:
            raise RuntimeError("EZVIZ " + str(meta.get("code", "")) + " " + str(meta.get("message", ""))[:80])
        self._cloud_session = (time.monotonic(), session)
        return session

    async def cloud_ptz(self, serial: str, direction: str, action: str) -> None:
        _, base = self._cloud_base()
        url = base + "/v3/devices/" + quote(serial, safe="") + "/ptzControl"
        data = {"command": direction.upper(), "action": action.upper(), "channelNo": "1", "speed": "5",
                "uuid": str(uuid.uuid4()), "serial": serial}
        for attempt in (1, 2):
            session = await self.cloud_session(force=attempt == 2)
            async with self.v.session.put(url, data=data, headers=dict(EZ_HEADERS, sessionId=session),
                                          timeout=aiohttp.ClientTimeout(total=6)) as r:
                body = await r.json(content_type=None)
                status = r.status
            meta = body.get("meta", {}) if isinstance(body, dict) else {}
            code = str(meta.get("code", body.get("resultCode", "")) if isinstance(body, dict) else "")
            # sessione scaduta nel frattempo: se ne chiede una nuova e si riprova una volta
            if status == 401 and attempt == 1:
                continue
            if status == 401 or code not in ("200", "0"):
                raise RuntimeError("EZVIZ " + (code or str(status)) + " " + str(meta.get("message", ""))[:80])
            return

    # ------------------------------------------------------------------ Home Assistant
    async def refresh_devices(self, force: bool = False) -> None:
        if not force and self.devices and time.monotonic() - self.devices_at < 60:
            return
        async with self._lock:
            if not force and self.devices and time.monotonic() - self.devices_at < 60:
                return
            if not self.v.token or not self.v.session:
                return
            try:
                async with self.v.session.ws_connect(self.ha_ws, heartbeat=20) as ws:
                    if (await ws.receive_json(timeout=10)).get("type") != "auth_required":
                        return
                    await ws.send_json({"type": "auth", "access_token": self.v.token})
                    if (await ws.receive_json(timeout=10)).get("type") != "auth_ok":
                        return
                    await ws.send_json({"id": 1, "type": "config/device_registry/list"})
                    result = await ws.receive_json(timeout=WS_TIMEOUT)
                if result.get("success") and isinstance(result.get("result"), list):
                    self.devices = {d["id"]: d for d in result["result"] if isinstance(d, dict) and d.get("id")}
                    self.devices_at = time.monotonic()
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError):
                pass

    async def call(self, domain: str, service: str, data: dict) -> None:
        if not self.v.token or not self.v.session:
            raise web.HTTPBadGateway(text="Home Assistant non collegato")
        try:
            async with self.v.session.post(self.ha_rest + "/services/" + domain + "/" + service, json=data,
                                           headers={"Authorization": "Bearer " + self.v.token}) as r:
                if r.status >= 400:
                    text = (await r.text())[:200]
                    raise web.HTTPBadGateway(text="Home Assistant ha rifiutato il comando: " + (text or str(r.status)))
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise web.HTTPBadGateway(text="Home Assistant non risponde") from exc

    # ------------------------------------------------------------------ dispositivi della telecamera
    def _camera_entry(self, cid: str) -> dict | None:
        entity = self.v.config["cameras"].get(cid, {}).get("entity_id", "")
        return next((e for e in self.v.registry if e.get("entity_id") == entity), None)

    def ezviz_devices(self) -> list[dict]:
        ids = {e.get("device_id") for e in self.v.registry if e.get("platform") == "ezviz" and e.get("device_id")}
        out = []
        for did in ids:
            d = self.devices.get(did, {"id": did})
            out.append({"id": did, "name": d.get("name_by_user") or d.get("name") or did,
                        "model": d.get("model") or "", "serial": d.get("serial_number") or self._ezviz_serial(d)})
        return sorted(out, key=lambda d: d["name"].lower())

    @staticmethod
    def _ezviz_serial(dev: dict) -> str:
        for ident in dev.get("identifiers") or []:
            if isinstance(ident, (list, tuple)) and len(ident) == 2 and ident[0] == "ezviz":
                return str(ident[1])
        return ""

    def ezviz_device_for(self, cid: str) -> str:
        cam = self.v.config["cameras"].get(cid, {})
        manual = cam.get("ezviz_device", "")
        ez = {d["id"] for d in self.ezviz_devices()}
        if manual == "none":
            return ""
        if manual and manual in ez:
            return manual
        entry = self._camera_entry(cid)
        if not entry or not ez:
            return ""
        did = entry.get("device_id", "")
        if did in ez:
            return did
        dev = self.devices.get(did, {})
        macs = {_mac(c[1]) for c in dev.get("connections") or [] if isinstance(c, (list, tuple)) and len(c) == 2}
        macs.discard("")
        onvif_texts = [str(dev.get("serial_number") or "")]
        onvif_texts += [str(i[1]) for i in dev.get("identifiers") or [] if isinstance(i, (list, tuple)) and len(i) == 2]
        onvif_blob = _norm(" ".join(onvif_texts))
        names = {_norm(cam.get("name", "")), _norm(dev.get("name_by_user") or ""), _norm(dev.get("name") or "")}
        names.discard("")
        by_name = []
        for eid in ez:
            edev = self.devices.get(eid, {})
            emacs = {_mac(c[1]) for c in edev.get("connections") or [] if isinstance(c, (list, tuple)) and len(c) == 2}
            if macs & emacs:
                return eid
            serial = _norm(self._ezviz_serial(edev) or edev.get("serial_number") or "")
            if len(serial) >= 6 and serial in onvif_blob:
                return eid
            enames = {_norm(edev.get("name_by_user") or ""), _norm(edev.get("name") or "")}
            enames.discard("")
            if names & enames:
                by_name.append(eid)
        if len(by_name) == 1:
            return by_name[0]
        # una sola telecamera ONVIF e un solo dispositivo EZVIZ: sono la stessa
        if len(ez) == 1 and len(self.v.config["cameras"]) == 1:
            return next(iter(ez))
        return ""

    def entities_for(self, cid: str) -> list[dict]:
        """Entità comandabili della telecamera (ONVIF + EZVIZ), già filtrate."""
        entry = self._camera_entry(cid)
        devices = set()
        if entry and entry.get("device_id"):
            devices.add(entry["device_id"])
        ez = self.ezviz_device_for(cid)
        if ez:
            devices.add(ez)
        out = []
        for e in self.v.registry:
            entity = e.get("entity_id", "")
            domain = entity.split(".", 1)[0]
            if (e.get("device_id") not in devices or domain not in SETTING_DOMAINS
                    or e.get("disabled_by") or e.get("hidden_by") or entity not in self.v.states):
                continue
            out.append(e)
        return out

    # ------------------------------------------------------------------ tasti rapidi
    @staticmethod
    def _key(e: dict) -> str:
        tk = str(e.get("translation_key") or "")
        if tk:
            return tk
        return str(e.get("entity_id", "")).split(".", 1)[-1]

    def quick(self, cid: str) -> dict:
        ents = self.entities_for(cid)
        siren = next((e["entity_id"] for e in ents if e["entity_id"].startswith("siren.")), "")
        light = next((e["entity_id"] for e in ents if e["entity_id"].startswith("light.")), "")
        if not light:
            light = next((e["entity_id"] for e in ents if e["entity_id"].startswith("switch.")
                          and (self._key(e) in FLASH_KEYS or self._key(e).endswith("flashlight")
                               or e["entity_id"].endswith("_flashlight") or e["entity_id"].endswith("_floodlight"))), "")
        ptz = {}
        for e in ents:
            if not e["entity_id"].startswith("button."):
                continue
            key = self._key(e)
            for d in PTZ_DIRS:
                if key == "ptz_" + d or e["entity_id"].endswith("_ptz_" + d) or key.endswith("ptz_" + d):
                    ptz.setdefault(d, e["entity_id"])
        return {"siren": siren, "light": light, "ptz": ptz if len(ptz) == 4 else {}}

    def local_voice(self, cid):
        source = getattr(self.v,"sources",{}).get(cid, "")
        if not source.startswith("onvif://") or not self.devices:
            return None
        serial = self.ezviz_serial_for(cid)
        if not re.fullmatch(r"[a-zA-Z0-9]{6,24}", serial):
            return None
        return source, serial

    def offers_voice(self, cid):
        return bool(self.talk_codec(cid) or self.local_voice(cid))

    def camera_flags(self, cid: str) -> dict:
        q = self.quick(cid)
        return {"ezPtz": bool(q["ptz"]), "ezSiren": bool(q["siren"]), "ezLight": bool(q["light"]),
                "talk": self.offers_voice(cid), "settings": bool(self.entities_for(cid))}

    def quick_state(self, cid: str) -> dict:
        q = self.quick(cid)
        st = self.v.states
        return {"ptz": bool(q["ptz"]), "siren": bool(q["siren"]), "light": bool(q["light"]),
                "sirenOn": st.get(q["siren"], {}).get("state") == "on" if q["siren"] else False,
                "lightOn": st.get(q["light"], {}).get("state") == "on" if q["light"] else False,
                "talk": self.offers_voice(cid),
                "ezviz": self.ezviz_device_for(cid) != ""}

    async def ptz(self, cid: str, direction: str, action: str) -> None:
        # Avvio e stop della stessa camera uno dopo l'altro, nell'ordine di arrivo: con un tocco breve lo
        # stop arrivava mentre l'avvio verso il cloud EZVIZ era ancora in corso, veniva ignorato e la camera
        # continuava a girare fino al fermo di sicurezza (25 s).
        lock = self._ptz_locks.setdefault(cid, asyncio.Lock())
        async with lock:
            await self._ptz_locked(cid, direction, action)

    async def _ptz_locked(self, cid: str, direction: str, action: str) -> None:
        q = self.quick(cid)
        button = q["ptz"].get(direction)
        if not button:
            raise web.HTTPNotFound(text="PTZ non disponibile per questa telecamera")
        old = self._ptz.pop(cid, None)
        if old:
            old.cancel()
        moving = self._cloud_moving.pop(cid, None)
        stopper = self._cloud_stop.pop(cid, None)
        if stopper:
            stopper.cancel()
        if action != "start":
            if moving:
                try:
                    await self.cloud_ptz(moving[0], moving[1], "stop")
                except Exception as exc:
                    self.last_ptz[cid] = "stop: " + str(exc)[:120]
            return
        if moving:
            try:
                await self.cloud_ptz(moving[0], moving[1], "stop")
            except Exception:
                pass
        # 1) diretto sull'account EZVIZ: si muove finché tieni premuto, si ferma subito al rilascio
        serial = self.ezviz_serial_for(cid)
        if serial and self.ezviz_cloud():
            try:
                await self.cloud_ptz(serial, direction, "start")
                self._cloud_moving[cid] = (serial, direction)
                self.last_ptz[cid] = "diretto ok"

                async def safety():          # se l'app perde il rilascio, si ferma da sola
                    try:
                        await asyncio.sleep(20)
                        if self._cloud_moving.pop(cid, None):
                            await self.cloud_ptz(serial, direction, "stop")
                    except (asyncio.CancelledError, Exception):
                        pass
                self._cloud_stop[cid] = asyncio.create_task(safety())
                return
            except Exception as exc:
                self.last_ptz[cid] = "diretto non riuscito, uso i pulsanti HA: " + str(exc)[:120]
        # 2) pulsanti PTZ di Home Assistant (un passo per pressione)
        await self.call("button", "press", {"entity_id": button})

        async def repeat():
            try:
                for _ in range(15):          # tenendo premuto continua a muovere (max ~20 s)
                    await asyncio.sleep(0.4)
                    await self.call("button", "press", {"entity_id": button})
            except (asyncio.CancelledError, web.HTTPException):
                pass
        self._ptz[cid] = asyncio.create_task(repeat())

    def _alarm_sound_select(self, cid: str) -> str:
        """Selettore EZVIZ "suono dell'allarme" (soft / intensive / silent) della telecamera."""
        for e in self.entities_for(cid):
            entity = e["entity_id"]
            if not entity.startswith("select."):
                continue
            key = self._key(e)
            if "alarm_sound" in key or entity.endswith("_alarm_sound_mode") or "suono_allarme" in entity:
                return entity
        return ""

    async def siren(self, cid: str, on: bool) -> None:
        entity = self.quick(cid)["siren"]
        if not entity:
            raise web.HTTPNotFound(text="Sirena non disponibile per questa telecamera")
        if on:
            self.interrupt_music()
        mode_entity = self._alarm_sound_select(cid)
        pending = self._siren_restore.get(cid)       # [scadenza, modo precedente, task]
        if on and pending:
            pending[0] = time.monotonic() + 70          # allarme ripetuto: si allunga solo il ripristino
        elif on and mode_entity:
            # La sirena EZVIZ usa il suono dell'allarme impostato nella camera: se è "silenzioso" la camera
            # lampeggia soltanto. Per il tempo dell'allarme lo si porta a "intenso", poi torna com'era
            # (così il rilevamento della camera non inizia a suonare da solo).
            mode = str(self.v.states.get(mode_entity, {}).get("state", ""))
            if mode.lower() in ("silent", "silenzioso", "0", "off"):
                await self.call("select", "select_option", {"entity_id": mode_entity, "option": "intensive"})
                self.v.states.setdefault(mode_entity, {})["state"] = "intensive"
                self.last_siren[cid] = "suono allarme era '" + mode + "': portato a intenso"
                await asyncio.sleep(1.0)
                slot = [time.monotonic() + 70, mode, None]

                async def back():
                    while time.monotonic() < slot[0]:   # la sirena EZVIZ si spegne da sola dopo circa un minuto
                        await asyncio.sleep(min(2.0, max(0.1, slot[0] - time.monotonic())))
                    self._siren_restore.pop(cid, None)
                    try:
                        await self.call("select", "select_option", {"entity_id": mode_entity, "option": slot[1]})
                        self.v.states.setdefault(mode_entity, {})["state"] = slot[1]
                    except Exception as exc:
                        self.last_siren[cid] = "ripristino suono allarme non riuscito: " + str(exc)[:100]
                slot[2] = asyncio.create_task(back())
                self._siren_restore[cid] = slot
            else:
                self.last_siren[cid] = "suono allarme: " + (mode or "sconosciuto")
        elif on:
            self.last_siren[cid] = "nessun selettore del suono allarme in Home Assistant"
        if on:
            self.speaker_stop_at = -10.0
        else:
            self.stop_tones(cid)
        await self.call("siren", "turn_on" if on else "turn_off", {"entity_id": entity})
        if not on and pending:
            pending[0] = time.monotonic() + 2           # spenta a mano: il suono torna subito com'era

    async def light(self, cid: str, on: bool) -> None:
        entity = self.quick(cid)["light"]
        if not entity:
            raise web.HTTPNotFound(text="Faretto non disponibile per questa telecamera")
        await self.call(entity.split(".", 1)[0], "turn_on" if on else "turn_off", {"entity_id": entity})

    # ------------------------------------------------------------------ impostazioni della telecamera
    def settings(self, cid: str) -> list[dict]:
        quick = self.quick(cid)
        hide = set(quick["ptz"].values())
        out = []
        for e in self.entities_for(cid):
            entity = e["entity_id"]
            if entity in hide:
                continue
            key = self._key(e)
            # ONVIF crea tergicristallo, autofocus e data/ora per tutte le telecamere: inutili qui
            if e.get("platform") == "onvif" and (key in ("wiper", "autofocus") or entity.endswith("_set_system_date_and_time")
                                                  or entity.endswith("_tergicristallo") or entity.endswith("_autofocus")):
                continue
            state = self.v.states.get(entity, {})
            attrs = state.get("attributes", {}) or {}
            domain = entity.split(".", 1)[0]
            name = e.get("name") or attrs.get("friendly_name") or e.get("original_name") or entity
            dev = self.devices.get(e.get("device_id", ""), {})
            for dname in (dev.get("name_by_user") or "", dev.get("name") or "", dev.get("model") or ""):
                if dname and name.lower().startswith(dname.lower() + " "):
                    name = name[len(dname) + 1:]
            name = {"Reboot": "Riavvia la telecamera"}.get(name, name)
            item = {"entity": entity, "kind": domain, "name": name[:1].upper() + name[1:],
                    "state": state.get("state", ""), "group": "EZVIZ" if e.get("platform") == "ezviz" else "ONVIF",
                    "category": e.get("entity_category") or "",
                    "available": state.get("state") != "unavailable"}
            if domain == "select":
                item["options"] = [str(o) for o in attrs.get("options", []) if isinstance(o, (str, int, float))]
            elif domain == "number":
                for k in ("min", "max", "step"):
                    try:
                        item[k] = float(attrs.get(k))
                    except (TypeError, ValueError):
                        pass
                item["unit"] = attrs.get("unit_of_measurement") or ""
            elif domain == "light":
                try:
                    item["brightness"] = round(int(attrs.get("brightness") or 0) * 100 / 255)
                except (TypeError, ValueError):
                    item["brightness"] = 0
                modes = attrs.get("supported_color_modes") or []
                item["dimmable"] = any(m != "onoff" for m in modes)
            out.append(item)
        order = {"siren": 0, "light": 1, "switch": 2, "select": 3, "number": 4, "button": 5}
        out.sort(key=lambda i: (i["category"] == "diagnostic", order.get(i["kind"], 9), i["name"].lower()))
        return out

    async def set_setting(self, cid: str, entity: str, value: str) -> None:
        if not any(e["entity_id"] == entity for e in self.entities_for(cid)):
            raise web.HTTPNotFound(text="Impostazione non trovata per questa telecamera")
        domain = entity.split(".", 1)[0]
        data = {"entity_id": entity}
        if domain in ("switch", "siren"):
            await self.call(domain, "turn_on" if value in ("1", "on", "true") else "turn_off", data)
        elif domain == "light":
            if value in ("0", "off", "false"):
                await self.call("light", "turn_off", data)
            else:
                if value not in ("1", "on", "true"):
                    try:
                        data["brightness_pct"] = max(1, min(100, int(float(value))))
                    except ValueError:
                        raise web.HTTPBadRequest(text="Luminosità non valida")
                await self.call("light", "turn_on", data)
        elif domain == "select":
            await self.call("select", "select_option", dict(data, option=value))
        elif domain == "number":
            try:
                await self.call("number", "set_value", dict(data, value=float(value)))
            except ValueError:
                raise web.HTTPBadRequest(text="Valore non valido")
        elif domain == "button":
            await self.call("button", "press", data)
        else:
            raise web.HTTPBadRequest(text="Impostazione non modificabile")
        # aggiorna subito lo stato visto dalle app
        await asyncio.sleep(0.6)
        try:
            async with self.v.session.get(self.ha_rest + "/states/" + quote(entity, safe=""),
                                          headers={"Authorization": "Bearer " + self.v.token}) as r:
                if r.status == 200:
                    self.v.states[entity] = await r.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass

    # ------------------------------------------------------------------ parla (audio verso la telecamera)
    async def whistle_info(self, cid: str) -> dict:
        """Explicit read-only check, independent of PTZ and the alarm path."""
        serial = self.ezviz_serial_for(cid)
        if not serial or not self.ezviz_cloud():
            return {}
        last, result = self.whistle_cache.get(serial, (-600., {}))
        if time.monotonic() - last < 60:
            return result
        self.whistle_cache[serial] = time.monotonic(), {}
        try:
            _, base = self._cloud_base()
            if not base.startswith("https://"):
                return {}
            async with asyncio.timeout(9):
                session = await self.cloud_session()
                for scope in ("Device", "Channel"):
                    url = base + "/v3/devices/" + quote(serial, safe="") + "/alarm/getWhistleStatusBy" + scope
                    async with self.v.session.get(url, headers=dict(EZ_HEADERS, sessionId=session),
                            allow_redirects=False, timeout=aiohttp.ClientTimeout(total=3)) as r:
                        if r.status != 200:
                            continue
                        body = await r.json(content_type=None)
                    if isinstance(body, dict) and str((body.get("meta") or {}).get("code", "")) in ("0", "200"):
                        fields = whistle_fields(body)
                        if fields:
                            self.whistle_cache[serial] = time.monotonic(), fields
                            return fields
        except (ValueError, AttributeError, RuntimeError, TimeoutError, aiohttp.ClientError):
            pass
        return {}

    async def cloud_audio(self, cid):
        serial = self.ezviz_serial_for(cid)
        if not re.fullmatch(r"[a-zA-Z0-9]{6,24}", serial) or not self.ezviz_cloud():
            return {}
        try:
            _, base = self._cloud_base()
            if not base.startswith("https://"):
                return {}
            async with asyncio.timeout(9):
                session = await self.cloud_session()
                async def fetch(path, params=None):
                    try:
                        async with self.v.session.get(base.rstrip("/") + path, params=params,
                                headers=dict(EZ_HEADERS, sessionId=session), allow_redirects=False,
                                timeout=aiohttp.ClientTimeout(total=4)) as r:
                            if r.status != 200:
                                return {}
                            payload = await r.json(content_type=None)
                        if isinstance(payload, dict) and str((payload.get("meta") or {}).get("code")) in ("0", "200"):
                            return payload
                    except (ValueError, AttributeError, TimeoutError, aiohttp.ClientError):
                        pass
                    return {}
                page, speaker = await asyncio.gather(
                    fetch("/v3/userdevices/v1/resources/" + serial, {"filter":"STATUS,FEATURE,PRODUCTS_INFO"}),
                    fetch("/v3/iot-feature/feature/" + serial + "/Video/1/SoundSetting/VolumeCfgList"))
                levels = {"voice": ezspeaker.voice_level(page, serial), "talk": ezspeaker.talk_level(speaker),
                          "mode":ezspeaker.talk_mode(page,serial)}
                if not page and not speaker:
                    return {"state":"unavailable"}
                return {k:v for k,v in levels.items() if v is not None} or {"state":"unsupported"}
        except Exception:
            return {"state":"unavailable"}

    def reset_speaker(self, cid):
        self._talk_cache.pop(cid, None)
        self.extra_probe.pop(cid, None)

    async def passive_talk(self, cid):
        # UI polling should not acquire a new RTSP session on a working speaker.
        if cid not in self.audio_test and cid not in self.tones and not self.offers_voice(cid):
            await self.probe_talk(cid)

    def test_allowed(self, cid):
        if cid in self.tones or cid in self.audio_test or cid in self.voices or time.monotonic()-self._talk.get(cid,-100) < 3:
            return False
        state = lambda k: self.v.states.get(k, {}).get("state")
        return (state("script.eac_vision_sirene") == "off"
                and state("input_boolean.eac_vision_solo_zone_ai") == "off"
                and state(self.quick(cid)["siren"]) == "off"
                and not getattr(getattr(self.v, "ai", None), "config", {}).get("zones_only", False))

    async def pause_check(self, cid, *, boot=False):
        # A manual, single-camera test. The normal recorder/AI loops release
        # their own processes. The deadline is independent of request lifetime.
        if self.v.speaker_pause or not self.test_allowed(cid) or not self.local_voice(cid):
            raise web.HTTPConflict(text="Prova non disponibile durante una chiamata o un allarme")
        stop = self.audio_test[cid] = threading.Event()
        begin = time.monotonic()
        end = self.v.speaker_pause[cid] = begin + (79 if boot else 14)
        origin = self.local_voice(cid)
        try:
            if boot:
                # The reboot remains a separate explicit HA action. A probe must
                # never press a device button, change its settings or loop forever.
                message = "La camera non è ancora raggiungibile"
                for elapsed in (46, 61, 73):
                    while time.monotonic() < begin + elapsed:
                        if (stop.is_set() or self.v.states.get("input_boolean.eac_vision_solo_zone_ai",{}).get("state")!="off"
                                or self.v.states.get("script.eac_vision_sirene",{}).get("state")!="off"
                                or getattr(self.v.ai,"config",{}).get("zones_only",False)):
                            return "Verifica annullata"
                        await asyncio.sleep(.35)
                    if (time.monotonic() > end-4 or stop.is_set() or self.local_voice(cid) != origin
                            or self.v.states.get("input_boolean.eac_vision_solo_zone_ai",{}).get("state")!="off"):
                        return "Verifica annullata"
                    if cid in self.v.recorders or cid in self.v.ai.watchers:
                        return "Verifica interrotta, EAC sta ancora usando la camera"
                    try:
                        async with asyncio.timeout(4.5):
                            ready,message = await asyncio.to_thread(ezspeaker.check_talk,*origin)
                    except TimeoutError:
                        return "Tempo di risposta superato"
                    if ready:
                        return "Voce prima del video · "+message
                    if "interruzione dopo" in message:
                        break
                return message
            active=[]
            while time.monotonic() < end-4:
                if stop.is_set() or self.v.states.get("input_boolean.eac_vision_solo_zone_ai",{}).get("state")!="off":
                    return "Verifica annullata"
                if cid not in self.v.recorders and cid not in self.v.ai.watchers:
                    async with asyncio.timeout(1), self.v.session.get(self.go_api+"/api/streams") as r:
                        if r.status != 200:
                            break
                        data=await r.json(content_type=None)
                    names=[cid,"ai_"+cid,"speaker_"+cid,"speaker_sub_"+cid]
                    active=[label for n,label in zip(names,("principale","secondario","voce","voce secondaria"))
                            if (data.get(n) or {}).get("consumers") or any(p.get("medias")
                                for p in (data.get(n) or {}).get("producers") or [])]
                    if not active:
                        await asyncio.sleep(1)
                        if stop.is_set():
                            return "Verifica annullata"
                        async with asyncio.timeout(4):
                            ready,reason=await asyncio.to_thread(ezspeaker.check_talk,*self.local_voice(cid))
                        return "Senza flussi EAC · "+reason
                await asyncio.sleep(.35)
            return "Verifica inconcludente, flussi attivi · "+(", ".join(active) or "registratore o AI")
        except Exception:
            return "Verifica locale non conclusa"
        finally:
            self.v.speaker_pause.pop(cid,None)
            self.audio_test.pop(cid,None)
            self.reset_speaker(cid)

    async def isolated_test(self, cid, route):
        if not self.test_allowed(cid):
            raise web.HTTPConflict(text="Prova bloccata. Controlla Solo zone, sirene e Parla.")
        entity = self.quick(cid)["siren"]
        stop = threading.Event()
        self.audio_test[cid] = stop
        try:
            if route in ("lan","measured"):
                source = self.v.sources.get(cid, "")
                serial = self.ezviz_serial_for(cid)
                when, origin, level = self.last_lan.get(cid, (-600, None, None))
                if origin != (serial, source) or level is None or time.monotonic() - when > 300:
                    return False, "Verifica prima il volume EZVIZ LAN"
                if route == "measured":
                    stream = self.v.recorder_audio_source.get(cid) or cid
                    return await ezspeaker.measured_test(source,serial,alarm_wave(3),stop,stream)
                return await asyncio.to_thread(ezspeaker.lan_test, source, serial, alarm_wave(3), stop)
            if route != "native":
                return False, "Prova non valida"
            deadline = time.monotonic()+3
            started = False
            try:
                try:
                    async with asyncio.timeout(3):
                        await self.call("siren", "turn_on", {"entity_id":entity})
                        started = True
                        while not stop.is_set() and time.monotonic() < deadline:
                            await asyncio.sleep(min(.08, deadline-time.monotonic()))
                except (TimeoutError, web.HTTPException):
                    pass
            finally:
                # The stop is independent of the browser and is also issued if
                # HA did not acknowledge start. Never cancel a real alarm.
                if self.v.states.get("script.eac_vision_sirene", {}).get("state") != "on":
                    for attempt in range(2):
                        try:
                            async with asyncio.timeout(5):
                                await self.call("siren", "turn_off", {"entity_id":entity})
                            break
                        except (TimeoutError, web.HTTPException):
                            if attempt:
                                raise web.HTTPBadGateway(text="Stop non confermato. Controlla la sirena in HA.")
            if not started:
                return False, "Avvio non confermato. Stop richiesto."
            return True, "Sirena EZVIZ · avvio e stop inviati senza Parla"
        finally:
            stop.set()
            self.audio_test.pop(cid, None)

    def talk_codec(self, cid: str) -> str:
        hit = self._talk_cache.get(cid)
        return hit[1] if hit else ""

    async def probe_talk(self, cid: str) -> str:
        """Codec del canale audio di ritorno (backchannel) annunciato dalla telecamera in go2rtc."""
        hit = self._talk_cache.get(cid)
        if hit and time.monotonic() - hit[0] < 120:
            return hit[1]
        onvif = getattr(self.v, "sources", {}).get(cid, "").startswith("onvif://")
        if onvif:
            # Never attach a sender to the recorder or the AI stream.
            async with self.probing.setdefault(cid, asyncio.Lock()):
                now = time.monotonic()
                last, codec = self.extra_probe.get(cid, (-3600., ""))
                if now - last > (1800 if codec else 60):
                    dest = "speaker_" + cid
                    codec = await self._speaker_codec(dest)
                    if not codec and self.speaker_reason.get(dest) not in ("access","timeout"):
                        other = await self.secondary_speaker(cid)
                        if other:
                            dest = other
                            codec = await self._speaker_codec(dest)
                    if not codec and self.speaker_reason.get(dest) not in ("access","timeout"):
                        other = "speaker_isapi_" + cid
                        codec = await self.isapi_speaker(cid, other)
                        if codec:
                            dest = other
                    if codec:
                        self.talk_dest[cid] = dest
                    else:
                        self.talk_dest.pop(cid, None)
                    self.extra_probe[cid] = (time.monotonic(), codec)
                if codec:
                    self.talk_dest.setdefault(cid, "speaker_" + cid)
                    self._talk_cache[cid] = (time.monotonic(), codec)
                    return codec
        else:
            low = getattr(getattr(self.v, "ai", None), "low_streams", {}).get(cid)
            for dest in (cid, low):
                if dest:
                    codec = await self._speaker_codec(dest)
                    if codec:
                        self.talk_dest[cid] = dest
                        self._talk_cache[cid] = (time.monotonic(), codec)
                        return codec
        self._talk_cache[cid] = (time.monotonic() - 90, "")
        return ""

    async def isapi_speaker(self, cid, dest):
        """Check only the existing camera and HTTP service. Never open a call here."""
        self.speaker_reason[dest] = "unavailable"
        source = getattr(self.v, "sources", {}).get(cid, "")
        try:
            uri = urlsplit(source)
            if (not self.v.session or uri.scheme != "onvif" or not uri.hostname
                    or not uri.username or not uri.password or dest != "speaker_isapi_" + cid):
                return ""
            ip = ip_address(uri.hostname)
            if (ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_unspecified or ip.is_multicast):
                return ""
            host = f"{ip}:{uri.port or 80}"
            user, password = unquote(uri.username), unquote(uri.password)
            auth = aiohttp.DigestAuthMiddleware(user, password)
            async with asyncio.timeout(3), aiohttp.ClientSession(middlewares=(auth,), trust_env=False) as session:
                url = "http://" + host + "/ISAPI/System/TwoWayAudio/channels"
                async with session.get(url, allow_redirects=False) as res:
                    if res.status != 200:
                        self.speaker_reason[dest] = "http_" + str(res.status)
                        return ""
                    body = bytearray()
                    async for block in res.content.iter_chunked(4096):
                        body.extend(block)
                        if len(body) > 32768:
                            return ""
            codec = self.isapi_codec(body)
            if not codec:
                self.speaker_reason[dest] = "no_output"
                return ""
            if self.v.sources.get(cid) != source:
                return ""
            # Register a separate audio sink on the private relay. Do not reconnect video.
            alias = f"isapi://{quote(user,safe='')}:{quote(password,safe='')}@{host}/"
            async with asyncio.timeout(2), self.v.session.put(self.go_api + "/api/streams",
                    params={"name":dest,"src":alias}) as reply:
                if reply.status in (200, 201, 204):
                    self.speaker_reason[dest] = "ready"
                    return codec
        except (ValueError, AttributeError, OSError, aiohttp.ClientError, TimeoutError):
            pass
        return ""

    @staticmethod
    def isapi_codec(body):
        if not body or b"<!DOCTYPE" in body.upper() or b"\x00" in body:
            return ""
        try:
            xml = ET.fromstring(body)
        except ET.ParseError:
            return ""
        rows = xml.findall("{*}TwoWayAudioChannel")
        if (len(rows) != 1 or rows[0].findtext("{*}id") != "1" or
                rows[0].findtext("{*}enabled") in ("false","0")):
            return ""
        return {"G.711ulaw":"pcmu","G.711alaw":"pcma"}.get(rows[0].findtext("{*}audioCompressionType"), "")

    async def secondary_speaker(self, cid):
        # Reuse only the profile that the same camera advertised to the AI.
        # An alternative speaker is a lazy relay alias. It must not be added
        # as another consumer to the recording or motion analysis streams.
        sources = getattr(self.v, "sources", {})
        src = sources.get(cid)
        cfg = self.speaker_alts.get(cid)
        if not cfg or cfg[0] != src or not self.v.session:
            return ""
        dest = "speaker_sub_" + cid
        try:
            async with asyncio.timeout(2), self.v.session.put(self.go_api + "/api/streams",
                    params={"name":dest, "src":cfg[1]+"#backchannel=1#timeout=70"}) as response:
                return dest if response.status in (200, 201, 204) else ""
        except (aiohttp.ClientError, TimeoutError):
            return ""

    @staticmethod
    def _reason(message):
        line = str(message).lower()
        if "401" in line or "403" in line or "unauthorized" in line:
            return "access"
        if "453" in line or "busy" in line or "too many" in line:
            return "busy"
        if "timeout" in line or "timed out" in line:
            return "timeout"
        if "wrong response on describe" in line or "describe" in line:
            return "describe"
        if "can't find stream" in line or "not found" in line:
            return "missing"
        return "unavailable"

    async def _speaker_codec(self, dest: str) -> str:
        # Audio-only first avoids opening a third video connection on cameras
        # already serving their main and low profile. Some cameras offer only
        # a video track plus backchannel, so retain the original video check.
        self.speaker_reason[dest] = "unavailable"
        try:
            assert self.v.session
            async with asyncio.timeout(4):
                for kind in (("audio","video") if dest.startswith("speaker_") else ("",)):
                    params = {"src":dest}
                    if kind:
                        params[kind] = "copy"
                    async with self.v.session.get(self.go_api + "/api/streams", params=params) as r:
                        if r.status != 200:
                            cause = self._reason(await r.content.read(1024))
                            self.speaker_reason[dest] = cause
                            if cause in ("access", "busy", "timeout"):
                                return ""
                            continue
                        info = await r.json(content_type=None)
                    for prod in (info or {}).get("producers") or []:
                        for media in prod.get("medias") or []:
                            m = str(media).lower()
                            if m.startswith("audio") and "sendonly" in m:
                                for name, codec in (("pcmu","pcmu"),("pcma","pcma"),("opus","opus"),
                                                    ("mpeg4-generic","aac"),("aac","aac")):
                                    if name in m:
                                        self.speaker_reason[dest] = "ready"
                                        return codec
                    self.speaker_reason[dest] = "no_output"
                    # A valid SDP describes all tracks irrespective of which
                    # one was requested. Do not start video just to repeat it.
                    return ""
        except TimeoutError:
            self.speaker_reason[dest] = "timeout"
        except Exception:
            pass
        return ""

    def stop_tones(self, cid=None) -> None:
        for name, stop in list(self.alarm_aac.items()):
            if cid is None or name == cid:
                stop.set()
        for name, stop in list(self.audio_test.items()):
            if cid is None or name == cid:
                stop.set()
        if cid is None:
            self.speaker_stop_at = time.monotonic()
            self.group_run = 0
            self.group_auto = False
            if self.group_ack:
                self.group_ack.cancel()
                self.group_ack = None
        for name, (stop, _) in list(self.tones.items()):
            if cid is None or cid == name:
                stop.set()

    def interrupt_music(self):
        if self.music:
            self.music.stop("MP3 interrotto per dare priorità all’antifurto.")

    def alarm_event(self, event):
        """Only accept a fresh request from the running, matching HA script."""
        data = event.get("data") or {}
        if not isinstance(data, dict):
            return
        script = self.v.states.get("script.eac_vision_sirene", {})
        context = (event.get("context") or {}).get("id")
        if not context or context != (script.get("context") or {}).get("id") or script.get("state") != "on":
            return
        action, run = data.get("command"), data.get("run")
        if type(run) is not int or not -500 <= int(time.time()*1000)-run <= 3000:
            return
        if action == "ferma":
            self.stop_tones()
            return
        if action not in ("avvia", "antifurto", "verifica") or run <= self.group_started:
            return
        if action == "antifurto" and self.v.states.get("input_boolean.eac_vision_solo_zone_ai", {}).get("state") != "on":
            return
        if self.group_run and int(time.time()*1000)-self.group_run > 61000:
            self.stop_tones()
            self.speaker_stop_at = -10.0
        if action != "verifica" and (time.monotonic()-self.speaker_stop_at < 4 or self.group_run):
            return
        targets, sweep, native = data.get("targets"), data.get("sweep"), data.get("native", [])
        if not all(isinstance(g, list) and len(g) <= 16 and
                   all(isinstance(x, str) and re.fullmatch(r"siren\.[a-z0-9_]+", x) for x in g)
                   and len(g) == len(set(g)) for g in (targets, sweep, native)):
            return
        if not targets or not (set(sweep) | set(native)) <= set(targets) or set(sweep) & set(native):
            return
        selected = {}
        built_in = []
        for cid, _ in self.v.configured():
            entity = self.quick(cid)["siren"]
            if entity in native:
                # The HA script owns these devices. Never open a second talk session.
                if entity not in built_in and self.v.states.get(entity, {}).get("state") in ("on","off"):
                    built_in.append(entity)
            elif entity in targets and self.local_voice(cid):
                selected.setdefault(entity, cid)
        if action == "verifica":
            # Check the mapping and acknowledgement only. No audio or device commands.
            if not self.group_run:
                self.group_ack = asyncio.create_task(self._ack_group(run, list(selected), True, built_in))
            return
        self.interrupt_music()
        self.group_auto = action == "antifurto"
        self.group_run = self.group_started = run
        self.group_entities = set(targets)
        for cid, _ in self.v.configured():
            if self.quick(cid)["siren"] in native:
                self.stop_tones(cid)
                if cid in self.voices:
                    self.voices[cid].set()
        deadline = time.monotonic() + min(60., 60. + run/1000 - time.time())
        ready = {}
        for entity, cid in selected.items():
            if cid in self.tones or cid in self.audio_test:
                continue
            ready[entity] = threading.Event()
            self.start_tone(cid, group=(entity in sweep, deadline, ready[entity]))
        self.group_ack = asyncio.create_task(self._collect_group(run, ready, selected, built_in))

    async def _collect_group(self, run, ready, selected, built_in):
        # HA handles only cameras that never accepted their first local frame.
        until = time.monotonic() + 4.5
        while time.monotonic() < until and self.group_run == run:
            if all(flag.is_set() or selected[e] not in self.tones for e, flag in ready.items()):
                break
            await asyncio.sleep(.05)
        if self.group_run != run:
            return
        sent = []
        for entity, flag in ready.items():
            if flag.is_set() and selected[entity] in self.tones:
                sent.append(entity)
            else:
                self.stop_tones(selected[entity])
        await self._ack_group(run, sent, False, built_in)

    async def _ack_group(self, run, names, check, built_in):
        # A check describes mappings. A real alarm confirms local first writes
        # only. HA retains the state of each integrated siren.
        confirmed = names + built_in if check else names
        body = {"state": str(len(confirmed)), "attributes": {"run": run, "confirmed": confirmed,
                "native": built_in, "lan": names, "check": check,
                "friendly_name": "EAC Vision · Ultima risposta sirene"}}
        try:
            async with self.v.session.post(self.ha_rest + "/states/sensor.eac_vision_riscontro_sirene",
                    headers={"Authorization":"Bearer "+self.v.token}, json=body,
                    timeout=aiohttp.ClientTimeout(total=1.5)) as res:
                if res.status in (200, 201):
                    return
        except (aiohttp.ClientError, TimeoutError):
            pass
        print("Riscontro sirene LAN non consegnato a Home Assistant", flush=True)

    def alarm_state(self, entity, state):
        if entity == "script.eac_vision_sirene":
            if state == "on":
                self.interrupt_music()
            elif self.group_run:
                self.stop_tones()
        if entity == "input_boolean.eac_vision_solo_zone_ai" and state != "on" and self.group_auto:
            self.stop_tones()

    def siren_change(self, entity: str, old: str, new: str) -> None:
        # Only react to real transitions, never to an HA startup or state restore.
        if old == new or not entity.startswith("siren."):
            return
        if ((entity in self.group_entities and (self.group_run or time.time()-self.group_started/1000 < 65))
                or (new == "on" and self.v.states.get("script.eac_vision_sirene", {}).get("state") == "on")):
            # Native fallback must never create a second 60-second speaker task.
            if new == "on":
                for cid, _ in self.v.configured():
                    if self.quick(cid)["siren"] == entity:
                        self.stop_tones(cid)
            return
        if new == "on" and (old != "off" or time.monotonic() - self.speaker_stop_at < 4):
            return
        if new != "on" and not self.tones:
            return
        for cid, _ in self.v.configured():
            if self.quick(cid)["siren"] != entity:
                continue
            if new == "on":
                self.interrupt_music()
                if cid in self.audio_test:
                    if self.v.states.get("script.eac_vision_sirene", {}).get("state") != "on":
                        return
                    self.audio_test[cid].set()
                self.start_tone(cid)
            else:
                self.stop_tones(cid)
            return

    def start_tone(self, cid: str, seconds: int = 60, *, group=None) -> asyncio.Task | None:
        if cid in self.tones:
            return None
        if cid in self.voices:
            self.voices[cid].set()
        stop = asyncio.Event()
        task = asyncio.create_task(self._play_tone(cid, seconds, stop, group))
        self.tones[cid] = (stop, task)
        return task

    async def _speaker_command(self, dest, src):
        async with self.v.session.post(self.go_api + "/api/streams",
                params={"dst": dest, "src": src}, timeout=aiohttp.ClientTimeout(total=4)) as r:
            if r.status >= 400:
                # Do not include upstream URLs, credentials or file paths in the UI.
                reason = "Canale di ritorno occupato" if "can't find consumer" in (await r.text()) else "Comando audio rifiutato"
                raise SpeakerRejected(reason + " (HTTP " + str(r.status) + ")")

    async def _speaker_packets(self, dest: str) -> int:
        # Count only senders on the dedicated RTSP session, not incoming
        # microphone bytes, the ffmpeg source or earlier live clients.
        try:
            async with asyncio.timeout(.65), self.v.session.get(self.go_api + "/api/streams",
                    params={"src": dest}) as r:
                body = await r.json(content_type=None) if r.status == 200 else {}
            return sum(int(sender.get("packets", 0))
                       for con in body.get("consumers") or [] if con.get("format_name") in ("rtsp","isapi")
                       for sender in con.get("senders") or []
                       if (sender.get("codec") or {}).get("codec_type") == "audio" and sender.get("bytes", 0))
        except (TimeoutError, aiohttp.ClientError, AttributeError, TypeError, ValueError):
            return 0

    async def _play_tone(self, cid, seconds, stop, group=None):
        path = None
        dest = None
        ok = False
        deadline = group[1] if group else time.monotonic() + seconds
        local_reason = ""
        try:
            link = self.local_voice(cid) if seconds == 60 else None
            if link:
                gate = self.alarm_aac[cid] = threading.Event()
                self.tone_status[cid] = "Apertura voce locale EZVIZ"
                attempted = False
                try:
                    async with self.prepare_alarm:
                        if stop.is_set() or gate.is_set():
                            return False
                        frames = await asyncio.to_thread(ezspeaker.alarm_frames, seconds, bool(group and group[0]))
                    async with self.audio_lock.setdefault(cid, asyncio.Lock()):
                        if stop.is_set() or gate.is_set():
                            return False
                        attempted = True
                        extra = {"on_first":group[2].set} if group else {}
                        outcome, local_reason = await asyncio.to_thread(ezspeaker.transmit, *link,
                                frames, gate, deadline, retry=True, **extra)
                    if outcome != "unopened":
                        self.tone_status[cid] = local_reason
                        return outcome in ("sent","stopped")
                except Exception:
                    # Only fall back on encoder failure, never after an uncertain write.
                    if attempted:
                        self.tone_status[cid] = "Invio locale interrotto. Nessuna ripetizione."
                        return False
                    local_reason = "Formato locale non disponibile"
                finally:
                    gate.set()
                    self.alarm_aac.pop(cid, None)
                if stop.is_set() or time.monotonic() >= deadline:
                    return False
            if group:
                self.tone_status[cid] = local_reason or "Canale LAN non disponibile"
                return False
            if not self.talk_codec(cid):
                self.reset_speaker(cid)
            codec = await self.probe_talk(cid)
            if not codec:
                self.tone_status[cid] = ((local_reason+" · ") if local_reason else "") + "Canale altoparlante non disponibile"
                return False
            if stop.is_set():
                return False
            fd, path = tempfile.mkstemp(prefix="eac-sirena-", suffix=".wav")
            with os.fdopen(fd, "wb") as f:
                f.write(alarm_wave(seconds))
            dest = self.talk_dest.get(cid, cid)
            self.tone_status[cid] = "Invio all’altoparlante"
            src = speaker_source(path, codec)
            async with self.audio_lock.setdefault(cid, asyncio.Lock()):
                if stop.is_set() or time.monotonic() >= deadline:
                    dest = None
                    return False
                await self._speaker_command(dest, src)
            ok = True
            if seconds == 3:
                deadline = time.monotonic() + 3
            if dest.startswith("speaker_"):
                for delay in (.7, .85, .55):
                    if stop.is_set() or time.monotonic() >= deadline:
                        break
                    try:
                        await asyncio.wait_for(stop.wait(), min(delay, max(0., deadline-time.monotonic())))
                        break
                    except asyncio.TimeoutError:
                        pass
                    if stop.is_set():
                        break
                    packets = await self._speaker_packets(dest)
                    if packets >= 4:
                        self.tone_status[cid] = f"{codec.upper()} · {packets} pacchetti nel canale di uscita"
                        break
                else:
                    ok = False
                    self.tone_status[cid] = "Comando accettato, nessun invio audio verificabile"
            # Do not cut short a real alarm if telemetry alone is unavailable.
            try:
                await asyncio.wait_for(stop.wait(), max(0., deadline - time.monotonic()))
            except asyncio.TimeoutError:
                pass
        except SpeakerRejected as exc:
            self.tone_status[cid] = str(exc)
            self._talk_cache.pop(cid, None)
        except (TimeoutError, aiohttp.ClientError):
            self.tone_status[cid] = "Nessuna risposta dal canale audio. Stop richiesto."
            self._talk_cache.pop(cid, None)
        except Exception:
            self.tone_status[cid] = "Invio su altoparlante non riuscito"
        finally:
            if dest:
                # An empty source stops the internal go2rtc producer, not the live stream.
                try:
                    await self._speaker_command(dest, "")
                    if ok:
                        info = self.tone_status.get(cid, "")
                        if "pacchetti" not in info:
                            info = "Comando accettato, audio non verificato"
                        self.tone_status[cid] = info + " · stop richiesto"
                except Exception:
                    self.tone_status[cid] = "Arresto audio non confermato"
                    ok = False
            if not ok:
                self.reset_speaker(cid)
            self.tones.pop(cid, None)
            if path:
                Path(path).unlink(missing_ok=True)
        return ok

    async def probe_all(self, cids) -> None:
        for cid in cids:
            await self.passive_talk(cid)

    async def talk(self, cid: str, request: web.Request) -> None:
        if cid in self.tones or cid in self.audio_test:
            raise web.HTTPConflict(text="Ferma la sirena prima di parlare")
        if cid in self.voices:
            raise web.HTTPConflict(text="È già in corso una chiamata su questa telecamera")
        link = self.local_voice(cid)
        codec = ""
        if not link:
            if not self.talk_codec(cid):
                self.reset_speaker(cid)
            codec = await self.probe_talk(cid)
            if not codec:
                raise web.HTTPNotFound(text="Questa telecamera non accetta l'audio dall'app (manca il canale audio di ritorno)")
        if time.monotonic() - self._talk.get(cid, 0) < 1:
            raise web.HTTPTooManyRequests(text="Attendi un momento")
        self._talk[cid] = time.monotonic()
        ext = {"audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mpeg": ".mp3"}.get(request.content_type, ".m4a")
        fd, path = tempfile.mkstemp(prefix="eac-talk-", suffix=ext)
        size = 0
        try:
            with os.fdopen(fd, "wb") as fh:
                while True:
                    chunk = await request.content.read(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_TALK_BYTES:
                        raise web.HTTPRequestEntityTooLarge(max_size=MAX_TALK_BYTES, actual_size=size)
                    fh.write(chunk)
            if size < 200:
                raise web.HTTPBadRequest(text="Messaggio vocale vuoto")
            if link:
                if cid in self.tones or cid in self.audio_test or cid in self.voices:
                    raise web.HTTPConflict(text="Canale audio in uso")
                gate = self.voices[cid] = threading.Event()
                try:
                    async with self.audio_lock.setdefault(cid, asyncio.Lock()):
                        if gate.is_set() or cid in self.tones:
                            raise web.HTTPConflict(text="Sirena attiva")
                        try:
                            frames = await asyncio.to_thread(ezspeaker.aac_frames,voice=Path(path))
                        except Exception:
                            raise web.HTTPBadRequest(text="Formato del messaggio vocale non valido") from None
                        outcome, message = await asyncio.to_thread(ezspeaker.transmit, *link, frames, gate,
                                time.monotonic()+65, retry=True)
                        self.tone_status[cid] = message
                        if outcome == "sent":
                            return
                        if outcome != "unopened" or gate.is_set():
                            raise web.HTTPBadGateway(text=message)
                finally:
                    gate.set()
                    self.voices.pop(cid, None)
                if cid in self.tones or cid in self.audio_test:
                    raise web.HTTPConflict(text="Sirena attiva")
                self.reset_speaker(cid)
                codec = await self.probe_talk(cid)
                if not codec:
                    raise web.HTTPBadGateway(text=message+" · ritorno ONVIF non disponibile")
            src = speaker_source(path, codec)
            assert self.v.session
            dest = self.talk_dest.get(cid, cid)
            async with self.audio_lock.setdefault(cid, asyncio.Lock()):
                if cid in self.tones or cid in self.audio_test:
                    raise web.HTTPConflict(text="Ferma la sirena prima di parlare")
                try:
                    async with asyncio.timeout(5), self.v.session.post(self.go_api + "/api/streams",
                            params={"dst":dest, "src":src}) as r:
                        if r.status >= 400:
                            self.reset_speaker(cid)
                            raise web.HTTPBadGateway(text="Canale audio rifiutato. Riprova dopo la chiusura della chiamata.")
                except (TimeoutError, aiohttp.ClientError):
                    self.reset_speaker(cid)
                    raise web.HTTPBadGateway(text="Invio voce non confermato. Nessuna ripetizione automatica.") from None
                if dest.startswith("speaker_"):
                    # Check the dedicated sender only. A timeout is ambiguous:
                    # never replay a voice message, even if its status is missing.
                    for delay in (.38, .44):
                        await asyncio.sleep(delay)
                        if cid in self.tones:
                            break
                        packets = await self._speaker_packets(dest)
                        if packets:
                            self.tone_status[cid] = f"Parla · {packets} pacchetti in uscita · ascolto non verificato"
                            break
                    else:
                        self.reset_speaker(cid)
                        self.tone_status[cid] = "Parla · nessun invio verificabile, nuova verifica al prossimo uso"
                        asyncio.get_running_loop().call_later(90, lambda temp=Path(path): temp.unlink(missing_ok=True))
                        path = ""
                        raise web.HTTPBadGateway(text=self.tone_status[cid])
            # go2rtc legge il file mentre lo invia: lo cancelliamo dopo la riproduzione
            asyncio.get_running_loop().call_later(90, lambda temp=Path(path): temp.unlink(missing_ok=True))
            path = ""
        finally:
            if path:
                Path(path).unlink(missing_ok=True)


AUDIO_ZERO_DB = -90.5      # picco sotto questa soglia = campioni tutti a zero
# Le EZVIZ (es. H8c) azzerano l'audio quando c'è silenzio: un posto tranquillo di notte manda
# zeri per ore. Si interviene solo se non arriva NESSUN suono per 8 ore di fila.
AUDIO_DEAD_AFTER = 8 * 3600
AUDIO_FIX_EVERY = 24 * 3600


async def audio_level(c: "Controls", cid: str, seconds: int = 15) -> float | None:
    """Picco (dB) della traccia audio dal vivo, None se la telecamera non ha audio."""
    ffmpeg = os.environ.get("EAC_FFMPEG", "/usr/bin/ffmpeg")
    if not os.path.exists(ffmpeg):
        return None
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-nostats", "-rtsp_transport", "tcp", "-i", "rtsp://127.0.0.1:18554/" + cid,
        "-t", str(seconds), "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), seconds + 30)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    m = re.search(r"max_volume:\s*(-?[0-9.]+|-inf) dB", err.decode(errors="ignore"))
    if not m:
        return None
    return -91.0 if m.group(1) == "-inf" else float(m.group(1))


async def audio_check(c: "Controls", cid: str) -> None:
    if getattr(c.v,"speaker_pause",{}).get(cid,0)>time.monotonic():
        return
    now = time.time()
    g = c.audio_guard.setdefault(cid, {"heard": now, "fixed_at": 0.0})
    level = await audio_level(c, cid)
    g["level"] = level
    g["checked"] = time.strftime("%H:%M")
    if level is None:
        g["heard"] = now
        g["state"] = "nessuna traccia audio"
        return
    if level > AUDIO_ZERO_DB:
        g["heard"] = now
        g["state"] = "ok"
        return
    quiet = now - g["heard"]
    g["state"] = "silenzio da %d min" % (quiet // 60)
    if quiet < AUDIO_DEAD_AFTER or now - g["fixed_at"] < AUDIO_FIX_EVERY:
        return
    await c.refresh_devices(force=True)
    done = []
    for e in c.entities_for(cid):
        entity = e["entity_id"]
        domain = entity.split(".", 1)[0]
        if domain == "switch" and c._key(e) == "audio" and c.v.states.get(entity, {}).get("state") == "off":
            await c.call("switch", "turn_on", {"entity_id": entity})
            done.append("microfono acceso")
    reboot = [e["entity_id"] for e in c.entities_for(cid) if e["entity_id"].startswith("button.")
              and (c._key(e) == "reboot" or e["entity_id"].endswith("_reboot"))]
    if reboot:
        await asyncio.sleep(3)
        await c.call("button", "press", {"entity_id": reboot[0]})
        done.append("telecamera riavviata")
    g["fixed_at"] = time.time()
    g["heard"] = time.time()
    g["state"] = ("riparata: " + ", ".join(done)) if done else "audio muto: nessun comando di riavvio in Home Assistant"
    g["fixed"] = time.strftime("%d/%m %H:%M")
    print("EAC Vision: audio muto su " + cid + " -> " + g["state"], flush=True)


async def audio_guard_loop(c: "Controls") -> None:
    await asyncio.sleep(180)
    while True:
        try:
            relay = getattr(c.v, "relay", None)
            if relay and relay.returncode is None:
                for cid, _ in c.v.configured():
                    try:
                        await audio_check(c, cid)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        c.audio_guard.setdefault(cid, {"heard": time.time(), "fixed_at": 0.0})["state"] = "errore: " + str(exc)[:80]
                    await asyncio.sleep(3)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(600)


async def diagnostics(c: "Controls") -> dict:
    out = {"ezviz_cloud": bool(c.ezviz_cloud()), "ptz": c.last_ptz, "siren": c.last_siren, "streams": {}, "talk": {k: v[1] for k, v in c._talk_cache.items()}}
    try:
        async with c.v.session.get(c.go_api + "/api/streams") as r:
            info = await r.json(content_type=None)
        for name, s in (info or {}).items():
            prods = []
            for p in (s or {}).get("producers") or []:
                prods.append({"medias": p.get("medias"), "url": str(p.get("url", ""))[:12]})
            out["streams"][name] = prods
    except Exception as exc:
        out["streams_error"] = str(exc)
    out["recorder_audio"] = dict(getattr(c.v, "recorder_audio_source", {}))
    out["audio_guard"] = c.audio_guard
    return out


def add_routes(app: web.Application, controls_of, cid_of, prefix: str = "/eacnvr") -> None:
    """Rotte per le app EAC Vision (LAN con chiave, prefix /eacnvr) e per il pannello (ingress, prefix /api/cam)."""

    async def quick(request):
        cid = cid_of(request)
        c = controls_of(request)
        await c.refresh_devices()
        await c.passive_talk(cid)
        return web.json_response(c.quick_state(cid))

    async def ptz(request):
        cid = cid_of(request)
        c = controls_of(request)
        await c.refresh_devices()
        d = request.query.get("dir", "")
        a = request.query.get("action", "start")
        if d not in PTZ_DIRS or a not in ("start", "stop"):
            raise web.HTTPBadRequest(text="Direzione non valida")
        await c.ptz(cid, d, a)
        return web.json_response({"ok": True})

    async def sirens(request):
        values = request.query.getall("on", [])
        if values not in (["1"], ["0"]):
            raise web.HTTPBadRequest(text="Indica un solo comando sirene, 1 oppure 0")
        if prefix == "/api/cam" and request.headers.get("X-EAC-Control") != "sirens":
            raise web.HTTPForbidden(text="Usa il pulsante Sirene di EAC Vision")
        c = controls_of(request)
        start = values == ["1"]
        script = "script.eac_vision_sirene"
        requested = time.monotonic()
        if not start:
            # Signal all running audio threads before waiting for a slow HA call.
            c.stop_tones()
        async with c.group_commands:
            state = c.v.states.get(script, {}).get("state")
            if start and state not in ("on", "off"):
                raise web.HTTPConflict(text="Script EAC Vision Sirene non disponibile in Home Assistant")
            if start and (state == "on" or c.group_run or requested <= c.speaker_stop_at):
                raise web.HTTPConflict(text="Ciclo sirene già in corso")
            if start:
                c.interrupt_music()
                c.speaker_stop_at = -10.0
            else:
                c.stop_tones()
            # Restart the dedicated HA script with an explicit stop. Turning off
            # the script itself would cancel its timer and leave sirens sounding.
            await c.call("script", "turn_on", {"entity_id": script,
                         "variables": {"comando": "avvia" if start else "ferma"}})
        if not start:
            # Only report a confirmed stop once the HA timer and speaker tasks are gone.
            check_entities = c.group_entities or {c.quick(cid)["siren"] for cid,_ in c.v.configured()
                                                 if c.quick(cid)["siren"]}
            def stopped():
                return (not c.tones and not c.alarm_aac and not c.audio_test and not c.group_run
                        and c.v.states.get(script, {}).get("state") == "off"
                        and bool(check_entities)
                        and all(c.v.states.get(entity, {}).get("state") == "off" for entity in check_entities))
            for _ in range(25):
                if stopped() or script not in c.v.states:
                    break
                await asyncio.sleep(.1)
            return web.json_response({"ok": True, "stopped": stopped()})
        return web.json_response({"ok": True})

    async def siren(request):
        cid = cid_of(request)
        c = controls_of(request)
        await c.refresh_devices()
        await c.siren(cid, request.query.get("on", "1") in ("1", "true", "on"))
        return web.json_response({"ok": True})

    async def light(request):
        cid = cid_of(request)
        c = controls_of(request)
        await c.refresh_devices()
        await c.light(cid, request.query.get("on", "1") in ("1", "true", "on"))
        return web.json_response({"ok": True})

    async def settings(request):
        cid = cid_of(request)
        c = controls_of(request)
        await c.refresh_devices()
        if request.method == "POST":
            entity = request.query.get("entity", "")
            value = request.query.get("value", "")
            if not entity:
                try:
                    body = await request.json()
                    entity, value = str(body.get("entity", "")), str(body.get("value", ""))
                except Exception:
                    raise web.HTTPBadRequest(text="Richiesta non valida")
            await c.set_setting(cid, entity, value)
        await c.passive_talk(cid)
        return web.json_response({"cam": cid, "quick": c.quick_state(cid), "items": c.settings(cid)})

    async def talk(request):
        cid = cid_of(request)
        await controls_of(request).talk(cid, request)
        return web.json_response({"ok": True})

    async def diag(request):
        return web.json_response(await diagnostics(controls_of(request)))

    async def output_level(request):
        if request.headers.get("X-EAC-Control") != "speaker-level":
            raise web.HTTPForbidden(text="Usa il comando volume in Configura")
        cid = cid_of(request)
        c = controls_of(request)
        if cid in c.tones or c.v.states.get("script.eac_vision_sirene", {}).get("state") == "on":
            raise web.HTTPConflict(text="Attendi la fine dell’allarme")
        params = request.query
        if not all(len(params.getall(k, []))==1 and re.fullmatch(r"-?[0-9]{1,5}",params[k])
                   for k in ("previous","level")):
            raise web.HTTPBadRequest(text="Indica il livello attuale e quello desiderato")
        info = await read_output_level(c.v.sources.get(cid, ""),
                                       change=(int(params["previous"]),int(params["level"])))
        if not info.get("confirmed"):
            raise web.HTTPConflict(text="Modifica non confermata dalla telecamera. Verifica nuovamente il livello.")
        return web.json_response({"level":info["level"]})

    async def speaker_check(request):
        if request.headers.get("X-EAC-Control") != "speaker-check":
            raise web.HTTPForbidden(text="Usa il pulsante di verifica")
        cid = cid_of(request)
        c = controls_of(request)
        if cid in c.tones or cid in c.audio_test or cid in c.voices:
            raise web.HTTPConflict(text="Attendi la fine dell’allarme o della chiamata")
        # A check requested by the operator must not display startup failures
        # cached by an automatic probe while the relay was still starting.
        when, _ = c.extra_probe.get(cid, (-3600., ""))
        if time.monotonic() - when > 10:
            c._talk_cache.pop(cid, None)
            c.extra_probe.pop(cid, None)
        codec = await c.probe_talk(cid)
        source = c.v.sources.get(cid, "")
        cloud, output = await asyncio.gather(c.cloud_audio(cid), read_output_level(source))
        alarm = await c.whistle_info(cid) if "voice" not in cloud else {}
        result = {"codec": codec, "separate": c.talk_dest.get(cid, "").startswith("speaker_"),
                  "alarm": alarm, "cloud": cloud, "output": output}
        if c.talk_dest.get(cid) == "speaker_sub_" + cid and codec:
            result["secondary"] = True
        if not codec:
            result["channels"] = [c.speaker_reason.get(k + cid) for k in ("speaker_", "speaker_sub_", "speaker_isapi_")]
        if c.talk_dest.get(cid) == "speaker_isapi_" + cid and codec:
            result["isapi"] = True
        return web.json_response(result)

    async def local_speaker(request):
        if request.headers.get("X-EAC-Control") != "speaker-lan":
            raise web.HTTPForbidden(text="Usa il pulsante EZVIZ LAN")
        cid, c = cid_of(request), controls_of(request)
        source = c.v.sources.get(cid, "")
        serial = c.ezviz_serial_for(cid)
        if not serial or not source or not c.test_allowed(cid):
            raise web.HTTPConflict(text="Verifica collegamento EZVIZ, Solo zone e sirene")
        origin = (serial, source)
        when, prev_origin, level = c.last_lan.get(cid, (-600, None, None))
        change = None
        if request.query.get("check") == "voice":
            if origin!=prev_origin or level is None or time.monotonic()-when > 300:
                raise web.HTTPConflict(text="Rileggi il livello locale prima della verifica")
            stop = threading.Event()
            c.audio_test[cid] = stop
            try:
                ready, message = await asyncio.to_thread(ezspeaker.check_talk,source,serial)
                return web.json_response({"ready":ready,"message":message})
            finally:
                c.audio_test.pop(cid,None)
        if request.query.get("level") is not None:
            if (not re.fullmatch(r"[0-9]{1,3}",request.query["level"]) or level is None or origin!=prev_origin
                    or time.monotonic()-when > 300 or str(level)!=request.query.get("previous")):
                raise web.HTTPConflict(text="Rileggi il livello locale prima della modifica")
            change = (level, int(request.query["level"]))
        elif time.monotonic()-when < 10:
            raise web.HTTPTooManyRequests(text="Attendi dieci secondi prima di ripetere la lettura")
        c.last_lan[cid] = (time.monotonic(), origin, None)
        info = await asyncio.to_thread(ezspeaker.inspect_level, source, serial, change=change)
        c.last_lan[cid] = (time.monotonic(), origin, info.get("level"))
        if change and not info.get("confirmed"):
            raise web.HTTPConflict(text="Volume EZVIZ LAN non confermato. Rileggi il livello.")
        return web.json_response(info)

    async def pause_check(request):
        if request.headers.get("X-EAC-Control") != "speaker-pause":
            raise web.HTTPForbidden(text="Usa il pulsante di verifica")
        cid,c = cid_of(request),controls_of(request)
        boot = request.query.get("mode") == "boot"
        if boot and request.headers.get("X-EAC-Confirm") != "voice-before-video":
            raise web.HTTPBadRequest(text="Conferma la pausa diagnostica al riavvio")
        msg = await asyncio.shield(c.pause_check(cid, boot=boot))
        return web.json_response({"message":msg+" · pausa terminata"})

    async def speaker_test(request):
        if request.headers.get("X-EAC-Control") != "speaker-test":
            raise web.HTTPForbidden(text="Usa il pulsante di prova altoparlante")
        cid = cid_of(request)
        c = controls_of(request)
        if c.v.states.get("script.eac_vision_sirene", {}).get("state") == "on":
            raise web.HTTPConflict(text="Attendi la fine dell’allarme")
        route = request.query.get("route", "talk")
        if route in ("lan","native","measured"):
            ok, status = await asyncio.shield(c.isolated_test(cid, route))
            if not ok:
                raise web.HTTPBadGateway(text=status)
            return web.json_response({"ok": True, "status":status})
        if route!="talk" or cid in c.audio_test or cid in c.voices:
            raise web.HTTPConflict(text="Prova non disponibile")
        task = c.start_tone(cid, 3)
        if task is None:
            raise web.HTTPConflict(text="Sirena già attiva")
        if not await asyncio.shield(task):
            raise web.HTTPBadGateway(text=c.tone_status.get(cid, "Prova non riuscita"))
        return web.json_response({"ok": True, "status": c.tone_status.get(cid, "")})

    if prefix != "/eacnvr":
        app.router.add_post(prefix + "/speaker-pause", pause_check)
        app.router.add_post(prefix + "/speaker-lan", local_speaker)
        app.router.add_post(prefix + "/speaker-level", output_level)
        app.router.add_post(prefix + "/speaker-check", speaker_check)
        app.router.add_post(prefix + "/speaker-test", speaker_test)
        app.router.add_get(prefix + "/diag", diag)
    elif os.environ.get("SUPERVISOR_TOKEN"):
        async def start_guard(app_):
            c = next((x.controls for x in app_.values() if hasattr(x, "controls")), None)
            if c and not c._guard_task:
                c._guard_task = asyncio.create_task(audio_guard_loop(c))

        app.on_startup.append(start_guard)
    app.router.add_get(prefix + "/controls", quick)
    app.router.add_get(prefix + "/ptz", ptz)
    app.router.add_post(prefix + "/ptz", ptz)
    app.router.add_post(prefix + "/sirens", sirens)
    app.router.add_get(prefix + "/siren", siren)
    app.router.add_post(prefix + "/siren", siren)
    app.router.add_get(prefix + "/light", light)
    app.router.add_post(prefix + "/light", light)
    app.router.add_get(prefix + "/camsettings", settings)
    app.router.add_post(prefix + "/camsettings", settings)
    app.router.add_post(prefix + "/talk", talk)
