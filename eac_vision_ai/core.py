"""Home Assistant discovery, go2rtc relay and recording without video transcoding."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import aiohttp
from noise import NoiseIndex
from mp4_compat import (AUDIO_TIMING, VIDEO_TIMING, Mp4Compatibility, Mp4Conversion, arrival_clock_file,
                        recorded_audio_samples, recorded_samples)

DATA = Path(os.environ.get("EAC_DATA", "/data"))
MEDIA = Path(os.environ.get("EAC_MEDIA", "/media"))
GO2RTC = os.environ.get("EAC_GO2RTC", "/usr/local/bin/go2rtc")
FFMPEG = os.environ.get("EAC_FFMPEG", "/usr/bin/ffmpeg")
HA_REST = os.environ.get("EAC_HA_REST", "http://supervisor/core/api")
HA_WS = os.environ.get("EAC_HA_WS", "ws://supervisor/core/websocket")
HA_CONFIG = Path(os.environ.get("EAC_HA_CONFIG", "/homeassistant"))
GO_API = "http://127.0.0.1:11984"
GO_RTSP = "rtsp://127.0.0.1:18554"
MAX_CAMERAS = 16
APP_NAME = "EAC Vision AI Home Assistant"
APP_VERSION = "0.2.72"
# Con l'orologio di arrivo un fotogramma viene registrato uno o due secondi dopo essere stato ripreso
# (il nome del file è il secondo in cui si apre il segmento).
ARRIVAL_LATENCY = 1
FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.mp4$")


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def camera_id(entity_id: str) -> str:
    return "cam_" + hashlib.sha256(entity_id.encode()).hexdigest()[:12]


def valid_source(value: str) -> bool:
    try:
        if not isinstance(value, str):
            return False
        uri = urlsplit(value)
        return uri.scheme in {"rtsp", "rtsps", "onvif"} and bool(uri.hostname) and not any(c in value for c in "\r\n\0")
    except ValueError:
        return False


def onvif_source(data: dict, profile_token: str) -> str | None:
    """Build the same ONVIF profile source used by the HA camera entity."""
    host = str(data.get("host") or "").strip()
    if not host or any(ch in host for ch in "/?#@ \r\n\0"):
        return None
    try:
        port = int(data.get("port") or 80)
    except (TypeError, ValueError):
        return None
    if not 1 <= port <= 65535:
        return None
    try:
        if ipaddress.ip_address(host).version == 6:
            host = f"[{host}]"
    except ValueError:
        if ":" in host or "[" in host or "]" in host:
            return None
    user = str(data.get("username") or "")
    password = str(data.get("password") or "")
    credentials = quote(user, safe="") + (":" + quote(password, safe="") if password else "") + "@" if user else ""
    query = "?" + urlencode({"subtype": profile_token}) if profile_token else ""
    return f"onvif://{credentials}{host}:{port}{query}"


def onvif_config_entries() -> dict[str, dict]:
    path = HA_CONFIG / ".storage" / "core.config_entries"
    content = json.loads(path.read_text(encoding="utf-8"))
    entries = content.get("data", {}).get("entries", [])
    if not isinstance(entries, list):
        raise ValueError("Configurazione ONVIF di Home Assistant non valida")
    return {entry["entry_id"]: entry.get("data", {}) for entry in entries
            if isinstance(entry, dict) and entry.get("domain") == "onvif"
            and isinstance(entry.get("entry_id"), str) and isinstance(entry.get("data"), dict)}


def memory_available_mb() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def container_resources() -> dict:
    """Current cgroup usage; CPU percentage is one-core equivalent."""
    result = {"memory_mb": None, "cpu_usec": None}
    try:
        result["memory_mb"] = round(int(Path("/sys/fs/cgroup/memory.current").read_text()) / 1024**2)
    except (OSError, ValueError):
        pass
    try:
        for line in Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines():
            if line.startswith("usage_usec "):
                result["cpu_usec"] = int(line.split()[1])
                break
    except (OSError, ValueError, IndexError):
        pass
    return result


class Vision:
    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        self.config_path = DATA / "vision.json"
        try:
            self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.config = {}
        # Volatile maintenance window, never saved to the configuration.
        self.speaker_pause = {}
        self.config.setdefault("cameras", {})
        self.config.setdefault("storage_path", "")
        self.config.setdefault("storage_id", "")
        self.config.setdefault("selected", [])
        self.config.setdefault("show_names", True)
        self.config.setdefault("views", [])
        self.config.setdefault("retention_days", 3)
        self.config.setdefault("max_gb", 0)
        self.config.setdefault("protected_recordings", {})
        # Latenza delle telecamere (secondi): i nomi dei file segnano quando ffmpeg apre il segmento,
        # ma i fotogrammi dentro arrivano in ritardo. Fino alla 0.2.11 il ritardo dipendeva dai tempi
        # della telecamera (da 0 a 11 s, diverso per camera e per giorno) e si corregge a mano qui.
        # Le app mostrano l'orario vero dei fotogrammi sottraendolo dall'inizio di ogni segmento.
        # Dalla 0.2.12 i tempi vengono dall'orologio del registratore e l'orario è giusto da solo.
        self.config.setdefault("latency", 0)
        if self.config.get("record_policy") != "h24":
            for cam in self.config["cameras"].values():
                if valid_source(cam.get("source", "")):
                    cam["mode"] = "continuous"
            self.config["record_policy"] = "h24"
            self.save()
        # Sources from earlier versions are replaced by the ONVIF integration.
        old_sources = False
        for cam in self.config["cameras"].values():
            old_sources = cam.pop("source", None) is not None or old_sources
        if old_sources:
            self.save()
        self.secret_path = DATA / "client_key"
        if not self.secret_path.exists():
            self.secret_path.write_text(secrets.token_urlsafe(12), encoding="ascii")
            os.chmod(self.secret_path, 0o600)
        self.client_key = self.secret_path.read_text(encoding="ascii").strip()
        self.token = os.environ.get("SUPERVISOR_TOKEN", "")
        self.session: aiohttp.ClientSession | None = None
        self.registry: list[dict] = []
        self.states: dict[str, dict] = {}
        self.discovered: list[dict] = []
        self.sources: dict[str, str] = {}
        self.source_error = "In attesa della configurazione ONVIF di Home Assistant"
        self.ha_error = "In attesa di Home Assistant"
        self.relay: asyncio.subprocess.Process | None = None
        self.recorders: dict[str, asyncio.subprocess.Process] = {}
        self.recorder_audio_source: dict[str, str] = {}
        self.recorder_audio_started: dict[str, float] = {}
        self.audio_fallback_retry_at: dict[str, float] = {}
        self.progress_tasks: dict[str, asyncio.Task] = {}
        self.record_progress: dict[str, float] = {}
        self.last_clip: dict[str, tuple[float, str]] = {}
        self.record_fallback_until: dict[str, float] = {}
        self.record_failures: dict[str, int] = {}
        self.record_fallback: set[str] = set()
        self.record_errors: dict[str, str] = {}
        self.retry_at: dict[str, float] = {}
        # "Online" di una telecamera = il registratore riceve davvero i suoi fotogrammi. Il processo di
        # registrazione viene riavviato ogni 20 s anche con la telecamera staccata, quindi "processo attivo"
        # da solo non basta: lo stato oscillerebbe.
        self.recorder_started: dict[str, float] = {}
        self.frames_at: dict[str, float] = {}        # ultimo fotogramma ricevuto (orologio interno)
        self.failed_cameras: set[str] = set()        # registrazione caduta senza mai ricevere fotogrammi
        # prima registrazione fatta con l'orologio di arrivo, per telecamera (vedi arrival_clock_start)
        self.arrival_clock_since: dict[str, float] = {}
        self.arrival_clock_files: dict[str, int] = {}
        # finché ci sono registrazioni di prima, la correzione dell'orario a mano serve ancora
        self.manual_latency_checked_at = 0.0
        self.manual_latency_needed = True
        self.relay_retry_at = 0.0
        self.last_loop_error = ""
        self.motion_until: dict[str, float] = {}
        self.memory_paused = False
        self.tasks: list[asyncio.Task] = []
        self._usage_at = 0.0
        self.background_metrics = False
        self._usage_bytes = 0
        self._cpu_sample: tuple[float, int] | None = None
        self._audio_cache: dict[str, tuple[float, bool | None]] = {}
        self.noise = NoiseIndex(DATA, FFMPEG, self)
        self.mp4_compat = Mp4Compatibility(DATA, FFMPEG)
        self.mp4_convert = Mp4Conversion(DATA, FFMPEG)

    def set_client_key(self, value: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", value):
            raise ValueError("Il codice deve avere 12-64 caratteri: lettere, numeri, - o _")
        tmp = self.secret_path.with_suffix(".tmp")
        tmp.write_text(value, encoding="ascii")
        os.chmod(tmp, 0o600)
        tmp.replace(self.secret_path)
        self.client_key = value

    def usage_bytes(self) -> int:
        # The cleanup task refreshes this total every five minutes. Recount only
        # before its first run so status polling cannot repeatedly scan the NAS.
        if not self._usage_at and not self.background_metrics:
            self._usage_bytes = sum(p.stat().st_size for cid in self.config["cameras"]
                                    for p in self.recording_files(cid))
            self._usage_at = time.monotonic()
        return self._usage_bytes

    def save(self) -> None:
        atomic_json(self.config_path, self.config)

    async def start(self) -> None:
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        await self.start_relay()
        self.tasks = [asyncio.create_task(self.ha_loop()), asyncio.create_task(self.record_loop()), asyncio.create_task(self.cleanup_loop())]
        self.background_metrics = True
        self.noise.start()

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.noise.stop()
        await self.stop_all_recorders()
        await self.stop_relay()
        if self.session:
            await self.session.close()

    async def ha_registry(self) -> list[dict]:
        if not self.token:
            raise RuntimeError("SUPERVISOR_TOKEN mancante: installare come app di Home Assistant")
        assert self.session
        async with self.session.ws_connect(HA_WS, heartbeat=20) as ws:
            hello = await ws.receive_json(timeout=10)
            if hello.get("type") != "auth_required":
                raise RuntimeError("Handshake Home Assistant inatteso")
            await ws.send_json({"type": "auth", "access_token": self.token})
            auth = await ws.receive_json(timeout=10)
            if auth.get("type") != "auth_ok":
                raise RuntimeError("Autorizzazione Home Assistant fallita")
            await ws.send_json({"id": 1, "type": "config/entity_registry/list"})
            result = await ws.receive_json(timeout=15)
            if not result.get("success") or not isinstance(result.get("result"), list):
                raise RuntimeError("Registro entità ONVIF non disponibile")
            return result["result"]

    async def ha_states(self) -> dict[str, dict]:
        if not self.token:
            raise RuntimeError("SUPERVISOR_TOKEN mancante")
        assert self.session
        async with self.session.get(HA_REST + "/states", headers={"Authorization": "Bearer " + self.token}) as response:
            response.raise_for_status()
            rows = await response.json()
        if not isinstance(rows, list):
            raise RuntimeError("Stati Home Assistant non validi")
        return {row["entity_id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("entity_id"), str)}

    def sync_discovery(self) -> bool:
        motion_by_device: dict[str, str] = {}
        for ent in self.registry:
            entity = ent.get("entity_id", "")
            state = self.states.get(entity, {})
            if (ent.get("platform") == "onvif" and entity.startswith("binary_sensor.")
                    and state.get("attributes", {}).get("device_class") == "motion" and ent.get("device_id")):
                motion_by_device.setdefault(ent["device_id"], entity)
        found = []
        changed = False
        for ent in self.registry:
            entity = ent.get("entity_id", "")
            if ent.get("platform") != "onvif" or not entity.startswith("camera.") or entity not in self.states:
                continue
            cid = camera_id(entity)
            state = self.states[entity]
            item = {"id": cid, "entity_id": entity, "name": state.get("attributes", {}).get("friendly_name") or entity,
                    "motion_entity": motion_by_device.get(ent.get("device_id", ""), "")}
            found.append(item)
            if cid not in self.config["cameras"]:
                self.config["cameras"][cid] = {"entity_id": entity, "name": item["name"], "mode": "continuous", "motion_entity": item["motion_entity"]}
                changed = True
                if cid not in self.config["selected"] and len(self.config["selected"]) < MAX_CAMERAS:
                    self.config["selected"].append(cid)
            elif not self.config["cameras"][cid].get("motion_entity") and item["motion_entity"]:
                self.config["cameras"][cid]["motion_entity"] = item["motion_entity"]
                changed = True
        self.discovered = found
        if changed:
            self.save()
        try:
            entries = onvif_config_entries()
        except (OSError, ValueError, TypeError) as exc:
            self.source_error = "Configurazione ONVIF non leggibile: " + type(exc).__name__
            return False
        new_sources = {}
        for ent in self.registry:
            entity = ent.get("entity_id", "")
            if ent.get("platform") != "onvif" or not entity.startswith("camera.") or entity not in self.states:
                continue
            unique_id = ent.get("unique_id", "")
            profile = unique_id.rsplit("#", 1)[-1] if isinstance(unique_id, str) and "#" in unique_id else ""
            entry = entries.get(ent.get("config_entry_id", ""), {})
            source = onvif_source(entry, profile) if entry else None
            if source and profile and len(new_sources) < MAX_CAMERAS:
                new_sources[camera_id(entity)] = source
        self.source_error = ("" if len(new_sources) == len(found) else
                             "Alcune telecamere ONVIF non hanno un profilo utilizzabile; controlla l'integrazione in Home Assistant")
        changed_sources = new_sources != self.sources
        self.sources = new_sources
        return changed_sources

    async def refresh_ha(self, registry: bool = False) -> None:
        if registry:
            self.registry = await self.ha_registry()
        self.states = await self.ha_states()
        changed_sources = self.sync_discovery()
        if changed_sources:
            await self.restart_relay()
        self.ha_error = ""

    async def ha_loop(self) -> None:
        while True:
            try:
                await self.refresh_ha(registry=True)
                assert self.session
                async with self.session.ws_connect(HA_WS, heartbeat=25) as ws:
                    hello = await ws.receive_json(timeout=10)
                    if hello.get("type") != "auth_required":
                        raise RuntimeError("Handshake eventi Home Assistant inatteso")
                    await ws.send_json({"type": "auth", "access_token": self.token})
                    if (await ws.receive_json(timeout=10)).get("type") != "auth_ok":
                        raise RuntimeError("Eventi Home Assistant non autorizzati")
                    await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "state_changed"})
                    ack = await ws.receive_json(timeout=10)
                    if not ack.get("success"):
                        raise RuntimeError("Abbonamento ai movimenti non riuscito")
                    # Keep this subscription independent of the motion event stream.
                    await ws.send_json({"id": 2, "type": "subscribe_events", "event_type": "eac_vision_sirens"})
                    last_registry = time.monotonic()
                    while True:
                        timeout = max(1, 60 - (time.monotonic() - last_registry))
                        try:
                            message = await ws.receive_json(timeout=timeout)
                        except asyncio.TimeoutError:
                            message = None
                        if message and message.get("type") == "event":
                            if message.get("id") == 2:
                                if hasattr(self, "controls"):
                                    self.controls.alarm_event(message.get("event") or {})
                                continue
                            data = message.get("event", {}).get("data", {})
                            entity = data.get("entity_id")
                            if entity == "input_boolean.eac_vision_solo_zone_ai" and getattr(self, "ai", None):
                                self.ai.zone_sync.set()
                            if entity in ("script.eac_vision_sirene","input_boolean.eac_vision_solo_zone_ai") and hasattr(self, "controls"):
                                self.controls.alarm_state(entity, (data.get("new_state") or {}).get("state"))
                            if entity and entity.startswith("siren.") and hasattr(self, "controls"):
                                self.controls.siren_change(entity, (data.get("old_state") or {}).get("state"),
                                                           (data.get("new_state") or {}).get("state"))
                            if entity:
                                if data.get("new_state") is None:
                                    self.states.pop(entity, None)
                                else:
                                    self.states[entity] = data["new_state"]
                        if time.monotonic() - last_registry >= 60:
                            await self.refresh_ha(registry=True)
                            last_registry = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ha_error = str(exc)
                await asyncio.sleep(5)

    def configured(self) -> list[tuple[str, dict]]:
        return [(cid, cam) for cid, cam in self.config["cameras"].items() if cid in self.sources]

    def relay_config(self) -> str:
        lines = ['api:', '  listen: "127.0.0.1:11984"', 'rtsp:', '  listen: "127.0.0.1:18554"',
                 'webrtc:', '  listen: ""', 'srtp:', '  listen: ""', 'log:', '  level: warn', 'ffmpeg:',
                 '  eac_pcmu: "-af aresample=8000,asetnsamples=n=160:p=1 -c:a pcm_mulaw -ar:a 8000 -ac:a 1"',
                 '  eac_sync: "-analyzeduration 0 -probesize 32 -f aac -i {input}"',
                 'streams:']
        for cid, cam in self.configured():
            source = self.sources[cid]
            # Adding a talk track to an active RTSP producer reconnects the
            # recorder. Keep both viewing profiles receive-only on ONVIF.
            if source.startswith("onvif://"):
                lines.append("  speaker_" + cid + ": " + json.dumps(source + "#backchannel=1#timeout=70"))
                source += "#backchannel=0"
            lines.append("  " + cid + ": " + json.dumps(source))
            # Aliases are lazy: grid, AI and recorder never start an audio encoder.
            # Read only from the local relay. Pass native AAC through if available.
            for video in (cid, "ai_" + cid):
                for audio in (cid, "ai_" + cid):
                    name = "listen_" + video + "_" + audio
                    feeds = [GO_RTSP + "/" + video + ("?video&audio=aac" if video == audio else "?video")]
                    feeds.append("ffmpeg:" + GO_RTSP + "/" + audio + "?audio#audio=aac")
                    lines.append("  " + name + ": " + json.dumps(feeds))
        return "\n".join(lines) + "\n"

    async def start_relay(self) -> None:
        config = DATA / "go2rtc.yaml"
        config.write_text(self.relay_config(), encoding="utf-8")
        os.chmod(config, 0o600)
        if not Path(GO2RTC).exists():
            return
        self.relay = await asyncio.create_subprocess_exec(GO2RTC, "-config", str(config),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)

    async def stop_relay(self) -> None:
        if self.relay and self.relay.returncode is None:
            self.relay.terminate()
            try:
                await asyncio.wait_for(self.relay.wait(), 8)
            except asyncio.TimeoutError:
                self.relay.kill()
                await self.relay.wait()
        self.relay = None

    async def restart_relay(self) -> None:
        await self.stop_all_recorders()
        await self.stop_relay()
        self.relay_retry_at = 0
        await self.start_relay()

    def storage_root(self, require_space: bool = True) -> Path | None:
        raw = self.config.get("storage_path", "")
        marker = self.config.get("storage_id", "")
        if not raw or not marker:
            return None
        try:
            root = Path(raw).resolve(strict=True)
            media = MEDIA.resolve(strict=True)
            if not root.is_dir() or root == media or media not in root.parents:
                return None
            if (root / ".eacvision-storage-id").read_text(encoding="ascii").strip() != marker:
                return None
            if require_space and shutil.disk_usage(root).free < 2 * 1024**3:
                return None
            return root
        except (OSError, ValueError):
            return None

    def storage_status(self) -> dict:
        raw = self.config.get("storage_path", "")
        root = self.storage_root(require_space=False)
        valid = self.storage_root()
        disk = shutil.disk_usage(root) if root else None
        try:
            used_gb = round(self.usage_bytes() / 1024**3, 2) if root else None
        except OSError:
            used_gb = None
        reserve = max(2 * 1024**3, int(disk.total * .05)) if disk else 0
        return {"path": raw, "ready": bool(valid), "free_gb": round(disk.free / 1024**3, 1) if disk else None,
                "total_gb": round(disk.total / 1024**3, 1) if disk else None, "used_gb": used_gb,
                "reserve_gb": round(reserve / 1024**3, 1) if disk else None,
                "message": "Pronto" if valid else "Scegli un disco/NAS in /media e verifica almeno 2 GB liberi"}

    def set_storage(self, raw: str, retention_days: int, max_gb: int) -> None:
        candidate = Path(raw)
        root = candidate.resolve(strict=True)
        media = MEDIA.resolve(strict=True)
        if root == media or media not in root.parents or not root.is_dir():
            raise ValueError("Scegli una cartella già esistente dentro /media, sul disco o NAS montato")
        if not 1 <= retention_days <= 365 or not 0 <= max_gb <= 100000:
            raise ValueError("Limiti di conservazione non validi")
        if shutil.disk_usage(root).free < 2 * 1024**3:
            raise ValueError("Sono necessari almeno 2 GB liberi")
        marker_path = root / ".eacvision-storage-id"
        marker = marker_path.read_text(encoding="ascii").strip() if marker_path.exists() else secrets.token_urlsafe(18)
        if not marker_path.exists():
            marker_path.write_text(marker, encoding="ascii")
        self.config.update(storage_path=str(root), storage_id=marker, retention_days=retention_days, max_gb=max_gb)
        self.save()

    def set_recording_protection(self, cid: str, day: str, protected: bool) -> dict:
        if cid not in self.config["cameras"]:
            raise ValueError("Telecamera non trovata")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError("Giorno non valido")
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("Giorno non valido") from exc
        if protected and not self.recording_files(cid, day):
            raise ValueError("Nessun filmato di questa telecamera nel giorno scelto")
        protected_days = self.config.setdefault("protected_recordings", {})
        days = set(protected_days.get(cid, []))
        if protected:
            days.add(day)
        else:
            days.discard(day)
        if days:
            protected_days[cid] = sorted(days)
        else:
            protected_days.pop(cid, None)
        self.save()
        return protected_days

    def motion_active(self, cid: str, cam: dict) -> bool:
        entity = cam.get("motion_entity", "")
        active = bool(entity and self.states.get(entity, {}).get("state") == "on" and not self.ha_error)
        if active:
            self.motion_until[cid] = time.monotonic() + 20
        return active or time.monotonic() < self.motion_until.get(cid, 0)

    async def probe_audio_source(self, stream_name: str) -> bool:
        """Use a secondary ONVIF profile only when it actually offers audio."""
        probe = str(Path(FFMPEG).with_name("ffprobe"))
        try:
            proc = await asyncio.create_subprocess_exec(
                probe, "-v", "error", "-rtsp_transport", "tcp",
                "-i", GO_RTSP + "/" + stream_name + "?audio",
                "-select_streams", "a:0", "-show_entries", "stream=codec_type",
                "-of", "csv=p=0", stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL)
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), 10)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
                return False
            return proc.returncode == 0 and b"audio" in output
        except OSError:
            return False

    async def start_recorder(self, cid: str, root: Path, audio_source: str = "") -> None:
        folder = root / cid
        if folder.is_symlink():
            raise OSError("Cartella telecamera non valida")
        folder.mkdir(exist_ok=True)
        low = getattr(getattr(self, "ai", None), "low_streams", {}).get(cid)
        use_low = bool(low and time.monotonic() < self.record_fallback_until.get(cid, 0))
        if use_low:
            audio_source = ""
        # Video copied without re-encoding; optional camera audio is encoded as MP4-compatible AAC.
        # faststart: l'indice MP4 all'inizio del file, così le app (Android incluso) riproducono
        # il segmento senza dover prima leggere l'indice alla fine.
        args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-stats_period", "5",
                "-rtsp_transport", "tcp", "-use_wallclock_as_timestamps", "1",
                "-i", GO_RTSP + "/" + (low if use_low else cid)]
        if audio_source:
            # Keep the full-resolution main video, taking just the microphone
            # from an ONVIF secondary profile when the main profile lacks it.
            args += ["-rtsp_transport", "tcp", "-use_wallclock_as_timestamps", "1",
                     "-i", GO_RTSP + "/" + audio_source + "?audio"]
        args += ["-map", "0:v:0", "-map", "1:a:0" if audio_source else "0:a:0?",
                 # ritmo regolare dei fotogrammi e dell'audio, sempre seguendo l'orologio di arrivo
                 "-bsf:v", VIDEO_TIMING, "-bsf:a", AUDIO_TIMING,
                 "-c:v", "copy", "-c:a", "aac", "-b:a", "48k", "-ac", "1",
                "-f", "segment", "-segment_time", "30",
                "-segment_list", "pipe:1", "-segment_list_type", "flat",
                "-segment_format_options", "movflags=+faststart:use_editlist=0",
                "-segment_atclocktime", "1", "-reset_timestamps", "1", "-strftime", "1",
                str(folder / "%Y-%m-%d_%H-%M-%S.mp4")]
        try:
            self.recorders[cid] = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            self.recorder_audio_source[cid] = audio_source
            if audio_source:
                self.recorder_audio_started[cid] = time.monotonic()
            self._audio_cache.pop(cid, None)
            self.recorder_started[cid] = time.monotonic()
            self.record_progress[cid] = time.monotonic()
            self.last_clip.pop(cid, None)
            if use_low:
                self.record_fallback.add(cid)
            else:
                self.record_fallback.discard(cid)
            self.progress_tasks[cid] = asyncio.create_task(self.watch_progress(cid, self.recorders[cid], folder))
        except (OSError, ValueError) as exc:
            self.record_errors[cid] = type(exc).__name__
            self.retry_at[cid] = time.monotonic() + 30

    async def watch_progress(self, cid: str, proc: asyncio.subprocess.Process, folder: Path | None = None) -> None:
        # The audio clock keeps ticking even when the camera stops sending video.
        # FFmpeg emits frame= for the mapped video and a flat-list line per closed MP4.
        if not proc.stdout:
            return
        frames = 0
        try:
            while line := await proc.stdout.readline():
                if line.startswith(b"frame="):
                    try:
                        count = int(line.split(b"=", 1)[1])
                    except ValueError:
                        continue
                    if count > frames:
                        frames = count
                        self.record_progress[cid] = self.frames_at[cid] = time.monotonic()
                        self.failed_cameras.discard(cid)
                    continue
                name = line.strip().decode("utf-8", "replace")
                if folder is None or not FILE_RE.fullmatch(name):
                    continue
                path = folder / name
                if path.is_symlink() or not await asyncio.to_thread(recorded_samples, path, b"vide"):
                    self.record_errors[cid] = "Segmento senza video leggibile"
                    continue
                if self.last_clip.get(cid, (0, ""))[1] == name:
                    continue
                self.last_clip[cid] = (time.monotonic(), name)
                import centre
                centre.measured(self, cid, folder.parent, name)
                self.record_errors.pop(cid, None)
                if cid not in self.record_fallback:
                    self.record_failures.pop(cid, None)
        except (OSError, asyncio.CancelledError):
            return

    def clip_stalled(self, cid: str) -> bool:
        now = time.monotonic()
        last = self.last_clip.get(cid)
        return now - (last[0] if last else self.recorder_started.get(cid, now)) > 85

    def writing_video(self, cid: str) -> bool:
        proc = self.recorders.get(cid)
        return bool(proc and proc.returncode is None and cid in self.last_clip
                    and not self.clip_stalled(cid)
                    and time.monotonic() - self.record_progress.get(cid, 0) <= 25)

    def recorder_failure(self, cid: str) -> None:
        if cid in self.record_fallback:
            self.record_fallback_until.pop(cid, None)
            self.record_failures.pop(cid, None)
            return
        self.record_failures[cid] = self.record_failures.get(cid, 0) + 1
        if self.record_failures[cid] >= 2:
            self.record_fallback_until[cid] = time.monotonic() + 600
            self.record_failures.pop(cid, None)

    def recording_wanted(self, cid: str, cam: dict) -> bool:
        """True quando il registratore dovrebbe registrare questa telecamera adesso."""
        return bool(self.storage_root(require_space=False)) and not self.memory_paused \
            and self.relay is not None and self.relay.returncode is None \
            and (cam.get("mode") == "continuous" or (cam.get("mode") == "motion" and self.motion_active(cid, cam)))

    def camera_online(self, cid: str, cam: dict) -> bool | None:
        """La telecamera sta mandando video adesso. None = il registratore non la sta guardando
        (registrazione spenta, attesa del movimento, disco o motore video assente)."""
        if not self.recording_wanted(cid, cam):
            return None
        proc = self.recorders.get(cid)
        if proc is None or proc.returncode is not None:
            return False
        now = time.monotonic()
        if cid in self.frames_at:
            # fotogrammi arrivati di recente: la caduta di un processo non lo fa oscillare
            return now - self.frames_at[cid] < 20
        # Prima volta dopo l'avvio: si aspetta fino a 30 s il primo fotogramma, poi basta
        return cid not in self.failed_cameras and now - self.recorder_started.get(cid, now) < 30

    async def stop_recorder(self, cid: str) -> None:
        proc = self.recorders.pop(cid, None)
        if proc and proc.returncode is None:
            try:
                proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        task = self.progress_tasks.pop(cid, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.record_progress.pop(cid, None)
        self.record_fallback.discard(cid)
        self.recorder_audio_source.pop(cid, None)
        self.recorder_audio_started.pop(cid, None)

    async def stop_all_recorders(self) -> None:
        await asyncio.gather(*(self.stop_recorder(cid) for cid in list(self.recorders)))

    async def record_loop(self) -> None:
        while True:
            try:
                if self.relay and self.relay.returncode is not None:
                    await self.stop_all_recorders()
                    if time.monotonic() >= self.relay_retry_at:
                        print("EAC Vision: motore video terminato; riavvio tra i tentativi", flush=True)
                        self.relay_retry_at = time.monotonic() + 30
                        await self.start_relay()
                root = self.storage_root()
                available_mb = memory_available_mb()
                if available_mb is not None and available_mb < 256 and not self.memory_paused:
                    self.memory_paused = True
                    print("EAC Vision: memoria bassa; sospendo temporaneamente le registrazioni", flush=True)
                elif self.memory_paused and available_mb is not None and available_mb > 512:
                    self.memory_paused = False
                    print("EAC Vision: memoria recuperata; riprendo le registrazioni", flush=True)
                enabled = self.configured()[:MAX_CAMERAS]
                allowed = {cid for cid, cam in enabled if root and not self.memory_paused
                           and self.speaker_pause.get(cid,0) <= time.monotonic() and self.relay and self.relay.returncode is None
                           and (cam.get("mode") == "continuous" or (cam.get("mode") == "motion" and self.motion_active(cid, cam)))}
                for cid, proc in list(self.recorders.items()):
                    if proc.returncode is not None:
                        if cid in allowed:
                            self.recorder_failure(cid)
                        await self.stop_recorder(cid)
                        self.record_errors[cid] = "Stream interrotto: nuovo tentativo"
                        self.retry_at[cid] = time.monotonic() + 5
                        if self.frames_at.get(cid, 0) < self.recorder_started.get(cid, 0):
                            self.failed_cameras.add(cid)
                    elif cid in allowed and (time.monotonic() - self.record_progress.get(cid, 0) > 30
                                             or self.clip_stalled(cid)):
                        reason = "nessun nuovo MP4" if self.clip_stalled(cid) else "fotogrammi fermi"
                        self.recorder_failure(cid)
                        await self.stop_recorder(cid)
                        self.record_errors[cid] = "Stream bloccato: nuovo tentativo"
                        self.retry_at[cid] = time.monotonic() + 1
                        if self.frames_at.get(cid, 0) < self.recorder_started.get(cid, 0):
                            self.failed_cameras.add(cid)
                        print(f"EAC Vision: riavvio registrazione bloccata {cid} ({reason})", flush=True)
                    elif cid not in allowed:
                        await self.stop_recorder(cid)
                    elif cid in self.record_fallback:
                        if time.monotonic() >= self.record_fallback_until.get(cid, 0):
                            await self.stop_recorder(cid)
                    elif cid in allowed:
                        low_stream = getattr(getattr(self, "ai", None), "low_streams", {}).get(cid, "")
                        active_audio = self.recorder_audio_source.get(cid, "")
                        if active_audio and active_audio != low_stream:
                            # The secondary profile went away; keep recording video.
                            await self.stop_recorder(cid)
                        elif active_audio and time.monotonic() - self.recorder_audio_started.get(cid, 0) > 90 \
                                and self.recorded_audio(cid) is False:
                            self.audio_fallback_retry_at[cid] = time.monotonic() + 3600
                            await self.stop_recorder(cid)
                        elif not active_audio and low_stream and time.monotonic() >= self.audio_fallback_retry_at.get(cid, 0) \
                                and self.recorded_audio(cid) is False:
                            self.audio_fallback_retry_at[cid] = time.monotonic() + 300
                            if await self.probe_audio_source(low_stream):
                                await self.stop_recorder(cid)
                                await self.start_recorder(cid, root, low_stream)
                for cid in allowed:
                    if cid not in self.recorders and time.monotonic() >= self.retry_at.get(cid, 0):
                        await self.start_recorder(cid, root)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Isolate a bad camera or a disconnected NAS from the rest of Home Assistant.
                detail = type(exc).__name__ + ": " + str(exc)
                if detail != self.last_loop_error:
                    self.last_loop_error = detail
                    print("EAC Vision: controllo registrazione: " + detail, flush=True)
            await asyncio.sleep(5)

    def recording_files(self, cid: str, day: str = "") -> list[Path]:
        root = self.storage_root(require_space=False)
        if cid not in self.config["cameras"] or not root:
            return []
        folder = root / cid
        if not folder.is_dir() or folder.is_symlink():
            return []
        with os.scandir(folder) as entries:
            return sorted((folder / e.name for e in entries if FILE_RE.fullmatch(e.name)
                           and (not day or e.name.startswith(day)) and e.is_file(follow_symlinks=False)),
                          key=lambda p: p.name)

    def archive_index(self, cid, root=None):
        """Read-only playback index. Cleanup and watchdogs always use fresh scans."""
        root = root or self.storage_root(require_space=False)
        if cid not in self.config["cameras"] or not root:
            return {}, frozenset()
        folder = root / cid
        try:
            if folder.is_symlink() or not folder.is_dir():
                return {}, frozenset()
            stamp = folder.stat()
            key = (folder, stamp.st_dev, stamp.st_ino, stamp.st_mtime_ns, stamp.st_ctime_ns, cid in self.recorders)
            cache = vars(self).setdefault("_playback_index", {})
            prev = cache.get(cid)
            if prev and prev[0] == key and time.monotonic()-prev[1] < 25:
                return prev[2]
            with os.scandir(folder) as entries:
                names = sorted(e.name for e in entries if FILE_RE.fullmatch(e.name)
                               and e.is_file(follow_symlinks=False))
            if key[-1] and names:
                names.pop()
            days = {"": names}
            for name in names:
                days.setdefault(name[:10], []).append(name)
            data = days, frozenset(names)
            cache[cid] = key, time.monotonic(), data
            return data
        except OSError:
            return {}, frozenset()

    def playable(self, cid, path):
        root = self.storage_root(require_space=False)
        return bool(root and path.parent == root/cid and not path.parent.is_symlink()
                    and path.name in self.archive_index(cid,root)[1] and path.is_file() and not path.is_symlink())

    def completed_recording_files(self, cid: str, day: str = "") -> list[Path]:
        files = self.recording_files(cid)
        # Only the newest file of an active recorder can still lack the MP4 index.
        if cid in self.recorders and files:
            files = files[:-1]
        return [path for path in files if not day or path.name.startswith(day)]

    def arrival_clock_start(self, cid: str, names=None, folder=None) -> float:
        """Orario del primo file registrato con l'orologio di arrivo (dalla 0.2.12). Da lì in poi i
        fotogrammi arrivano uno o due secondi dopo essere stati ripresi, sempre: la correzione è fissa.
        Si cerca una volta sola per telecamera (i file sono in ordine di tempo: basta una ricerca binaria)."""
        since = self.arrival_clock_since.get(cid)
        if since is not None and since != float("inf"):
            return since
        files = names if names is not None else self.completed_recording_files(cid)
        def file_at(i):
            return folder / files[i] if names is not None else files[i]
        if since is None or self.arrival_clock_files.get(cid) != len(files):
            since = float("inf")
            if files and arrival_clock_file(file_at(-1)):
                low, high = 0, len(files) - 1
                while low < high:
                    middle = (low + high) // 2
                    if arrival_clock_file(file_at(middle)):
                        high = middle
                    else:
                        low = middle + 1
                since = datetime.strptime(file_at(low).stem, "%Y-%m-%d_%H-%M-%S").timestamp()
            self.arrival_clock_since[cid] = since
            self.arrival_clock_files[cid] = len(files)
        return since

    def recorded_latency(self, cid: str, start: float) -> int:
        """Secondi tra il momento in cui la telecamera riprende un fotogramma e l'orario del file che lo contiene."""
        if start >= self.arrival_clock_start(cid):
            return ARRIVAL_LATENCY
        return int(self.config.get("latency", 0) or 0)

    def manual_latency_in_use(self) -> bool:
        """True finché sul disco resta una registrazione precedente all'orologio di arrivo: solo per quella
        l'orario si corregge con il valore scelto a mano. Lo si ricontrolla un minuto sì e uno no."""
        now = time.monotonic()
        if not self.background_metrics and now >= self.manual_latency_checked_at:
            self.manual_latency_checked_at = now + 60
            lists = [self.completed_recording_files(cid) for cid in self.config["cameras"]]
            if any(lists):   # con il disco staccato non si trovano file: lo stato non cambia
                self.manual_latency_needed = any(not arrival_clock_file(files[0]) for files in lists if files)
        return self.manual_latency_needed

    def segments(self, cid: str, day: str = "") -> list[dict]:
        root = self.storage_root(require_space=False)
        if not root:
            return []
        index = self.archive_index(cid,root)[0]
        names = index.get(day, [])
        if not names:
            return []
        folder = root / cid
        since = self.arrival_clock_start(cid,index[""],folder)
        old = int(self.config.get("latency",0) or 0)
        prefix = "/eacnvr/file?cam=" + cid + "&name="
        def parse(name):
            try:
                return datetime.fromisoformat(name[:10]+"T"+name[11:19].replace("-",":")).timestamp()
            except (ValueError,OverflowError,OSError):
                return None
        times = list(map(parse,names))
        result = []
        for i,name in enumerate(names):
            try:
                start = times[i]
                if start is None:
                    continue
                next_start = times[i+1] if i+1<len(names) else None
                if next_start is None or next_start-start>600:
                    next_start = (folder/name).stat().st_mtime
                duration = max(1,min(600,next_start-start))
                start -= ARRIVAL_LATENCY if start >= since else old
                result.append({"start":start,"dur":duration,"name":name,"url":prefix+name,"live":False})
            except (OSError,ValueError):
                continue
        return result

    def days(self, cid: str) -> list[dict]:
        return [{"day": day} for day in sorted((day for day in self.archive_index(cid)[0] if day), reverse=True)]

    def recorded_audio(self, cid: str) -> bool | None:
        """Check that a completed file contains audio samples, at most every five minutes."""
        cached = self._audio_cache.get(cid)
        max_age = 60 if self.recorder_audio_source.get(cid) else 300
        if self.background_metrics:
            return cached[1] if cached else None
        if cached and time.monotonic() - cached[0] < max_age:
            return cached[1]
        result = None
        try:
            files = self.completed_recording_files(cid)
            if files:
                result = recorded_audio_samples(files[-1])
        except OSError:
            pass
        self._audio_cache[cid] = (time.monotonic(), result)
        return result

    async def cleanup_loop(self) -> None:
        while True:
            try:
                snapshot = await asyncio.to_thread(self.scan_archive)
                if snapshot:
                    self.cleanup_recordings(snapshot)
                    _, by_camera, _ = snapshot
                    oldest = [files[0] for cid, files in by_camera.items()
                              if len(files) > int(cid in self.recorders)]
                    if oldest:
                        self.manual_latency_needed = await asyncio.to_thread(
                            lambda: any(not arrival_clock_file(path) for path in oldest))
            except OSError as exc:
                print("EAC Vision: pulizia archivio: " + str(exc), flush=True)
            await asyncio.sleep(300)

    def scan_archive(self):
        root = self.storage_root(require_space=False)
        if not root:
            return
        by_camera = {cid: self.recording_files(cid) for cid in tuple(self.config["cameras"])}
        files = sorted((p for camera_files in by_camera.values() for p in camera_files), key=lambda p: p.name)
        file_stats = []
        for path in files:
            try:
                file_stats.append((path, path.stat()))
            except OSError:
                continue
        return root, by_camera, file_stats

    def cleanup_recordings(self, snapshot=None) -> None:
        snapshot = snapshot or self.scan_archive()
        if not snapshot:
            return
        root, by_camera, file_stats = snapshot
        if root != self.storage_root(require_space=False):
            return
        cutoff = time.time() - int(self.config.get("retention_days", 3)) * 86400
        active = set()
        for cid in tuple(self.recorders):
            owned = by_camera.get(cid, [])
            if owned:
                active.add(owned[-1])
        total = sum(stat.st_size for _, stat in file_stats)
        disk = shutil.disk_usage(root)
        configured_limit = int(self.config.get("max_gb", 0)) * 1024**3
        limit = configured_limit or int(disk.total * .8)
        reserve = max(2 * 1024**3, int(disk.total * .05))
        free = disk.free
        protected_days = self.config.get("protected_recordings", {})
        for path, stat in file_stats:
            try:
                if path in active:
                    continue
                if path.name[:10] in protected_days.get(path.parent.name, []):
                    continue
                if stat.st_mtime < cutoff or total > limit or free < reserve:
                    size = stat.st_size
                    path.unlink()
                    total -= size
                    free += size
            except OSError:
                continue
        self._usage_bytes = total
        self._usage_at = time.monotonic()

    def public_camera(self, cid: str, cam: dict) -> dict:
        return {"id": cid, "entity_id": cam.get("entity_id", ""), "name": cam.get("name", cid),
                "has_source": cid in self.sources, "mode": cam.get("mode", "off"),
                "motion_entity": cam.get("motion_entity", ""), "motion": self.states.get(cam.get("motion_entity", ""), {}).get("state") == "on",
                "recording": self.writing_video(cid),
                "last_clip": self.last_clip.get(cid, (0, ""))[1],
                "record_fallback": cid in self.record_fallback,
                "record_starting": cid in self.recorders and cid not in self.last_clip,
                "online": self.camera_online(cid, cam),
                "record_error": self.record_errors.get(cid, ""),
                "recorded_audio": self.recorded_audio(cid) if cam.get("mode") != "off" else None,
                "selected": cid in self.config["selected"]}

    def status(self, include_key: bool = False) -> dict:
        cams = [self.public_camera(cid, cam) for cid, cam in self.config["cameras"].items()
                if any(d["id"] == cid for d in self.discovered)]
        resources = container_resources()
        cpu = None
        if resources["cpu_usec"] is not None:
            now = time.monotonic()
            if self._cpu_sample:
                elapsed = now - self._cpu_sample[0]
                if elapsed > 0:
                    cpu = round(max(0, (resources["cpu_usec"] - self._cpu_sample[1]) / (elapsed * 10000)), 1)
            self._cpu_sample = (now, resources["cpu_usec"])
        result = {"name": APP_NAME, "version": APP_VERSION, "ha_error": self.ha_error, "source_error": self.source_error, "cameras": cams,
                  "storage": self.storage_status(), "relay": bool(self.relay and self.relay.returncode is None),
                  "ffmpeg": Path(FFMPEG).exists(),
                  "memory_available_mb": memory_available_mb(), "memory_paused": self.memory_paused,
                  "app_memory_mb": resources["memory_mb"], "app_cpu_percent": cpu,
                  "max_cameras": MAX_CAMERAS, "retention_days": self.config["retention_days"], "max_gb": self.config["max_gb"],
                  "protected_recordings": self.config.get("protected_recordings", {}),
                  "latency": int(self.config.get("latency", 0) or 0),
                  "latency_needed": self.manual_latency_in_use(),
                  "show_names": self.config["show_names"], "selected_order": list(self.config["selected"]),
                  "views": self.config.get("views", [])}
        if include_key:
            result["client_key"] = self.client_key
        return result
