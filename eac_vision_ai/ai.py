"""Motion-gated YOLOX Tiny detection for the amd64 Home Assistant app.

Light by design: hardware video decode when the mini PC offers VA-API, no
inference on a perfectly still scene beyond a periodic safety check, and a
zoomed "second look" only for small, distant objects before an event opens.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit, urlunsplit

import cv2
import numpy as np
import onnxruntime as ort
import aiohttp

import core
import centre
from engine import Engine, reap, journal

MODEL = Path(os.environ.get("EAC_AI_MODEL", "/opt/eac/ai/yolox_tiny.onnx"))
AI_INPUT_FPS = 3
VAAPI_DEVICE = os.environ.get("EAC_VAAPI_DEVICE", "/dev/dri/renderD128")
SMALL_H = .45          # boxes shorter than this get a zoomed second look
STILL_FRACTION = .0002  # below this the scene is considered perfectly still
STILL_INTERVAL_MS = 10000
ACTIVE_INTERVAL_MS = 667   # small local change (a far person at the gate): look often
ACTIVITY_HOLD_MS = 2000
STILL_AFTER_MS = 3000      # "still" only after 3 s without any small change
FOCUS_MAX_AREA = .25       # a localized change gets a zoomed look at that area
EVENT_ID = re.compile(r"^\d{8}-\d{6}-[a-f0-9]{8}$")
LABELS = ("persona", "veicolo", "animale")
CLASSES = {0: "persona", 1: "veicolo", 2: "veicolo", 3: "veicolo", 5: "veicolo", 7: "veicolo",
           14: "animale", 15: "animale", 16: "animale", 17: "animale", 18: "animale", 19: "animale"}


def ffmpeg_error(stderr: str, returncode: int | None) -> str:
    """Show the decoder failure without leaking ONVIF/RTSP credentials."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    detail = " · ".join(lines[-3:]) if lines else "Nessun dettaglio dal decoder"
    detail = re.sub(r"(?i)\b(?:rtsp|rtsps|onvif)://[^\s]+", "[flusso]", detail)
    detail = re.sub(r"(?i)(?:password|authorization)\s*[:=]\s*[^\s]+", "credenziali=[nascoste]", detail)
    return f"Video AI: FFmpeg terminato ({returncode if returncode is not None else '?'}) · {detail[:240]}"


async def collect_ffmpeg_errors(stream: asyncio.StreamReader, chunks: list[str]) -> None:
    while data := await stream.read(1024):
        chunks.append(data.decode("utf-8", "replace"))
        if len(chunks) > 8:
            del chunks[:-8]


def hw_decode_args(enabled: bool = True) -> list[str]:
    """Decode on the mini PC GPU (Intel/AMD VA-API) when the device is mapped."""
    if enabled and os.path.exists(VAAPI_DEVICE):
        return ["-hwaccel", "vaapi", "-hwaccel_device", VAAPI_DEVICE]
    return []


def ai_ffmpeg_args(url: str, hw: bool = True) -> list[str]:
    return [core.FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-threads", "1", *hw_decode_args(hw), "-rtsp_transport", "tcp",
            "-use_wallclock_as_timestamps", "1", "-i", url,
            "-map", "0:v:0", "-an", "-sn", "-vf",
            f"fps={AI_INPUT_FPS},scale=640:360:force_original_aspect_ratio=decrease:flags=bilinear,pad=640:360:(ow-iw)/2:(oh-ih)/2",
            "-pix_fmt", "bgr24", "-threads:v", "1", "-f", "rawvideo", "pipe:1"]


def substream_sources(source: str, discovered: dict) -> list[str]:
    """List other profiles for this ONVIF camera, preferring named low streams."""
    base = urlsplit(source)
    current = parse_qs(base.query).get("subtype", [""])[0]
    if base.scheme != "onvif" or not current or not isinstance(discovered, dict):
        return []
    candidates: list[tuple[bool, str]] = []
    for item in discovered.get("sources", []):
        if not isinstance(item, dict):
            continue
        candidate = urlsplit(str(item.get("url", "")))
        token = parse_qs(candidate.query).get("subtype", [""])[0]
        if (candidate.scheme, candidate.hostname, candidate.port, candidate.path) != (
                base.scheme, base.hostname, base.port, base.path):
            continue
        if not token or token == current or "snapshot" in candidate.query:
            continue
        url = urlunsplit((base.scheme, base.netloc, base.path, "subtype=" + quote(token, safe=""), ""))
        if url not in [value for _, value in candidates]:
            candidates.append((bool(re.search(r"(?i)(?:sub|low|secondary)", token)), url))
    return [url for _, url in sorted(candidates, key=lambda item: not item[0])]


def iou(a: list[float], b: list[float]) -> float:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    area = a[2] * a[3] + b[2] * b[3] - inter
    return inter / area if area > 0 else 0.0


def moving_in_box(mask: np.ndarray, box: list[float]) -> bool:
    """Check whether movement belongs to the detected object rather than elsewhere."""
    height, width = mask.shape[:2]
    x, y, w, h = box
    x0 = max(0, min(width, int(x * width)))
    y0 = max(0, min(height, int(y * height)))
    x1 = max(x0, min(width, int((x + w) * width + .999)))
    y1 = max(y0, min(height, int((y + h) * height + .999)))
    region = mask[y0:y1, x0:x1]
    return region.size > 0 and np.count_nonzero(region) >= max(4, region.size * .025)


def relevant_motion(label: str, detection: dict, mask: np.ndarray) -> bool:
    """Keep uncertain moving objects, without dropping a real distant person."""
    if label == "veicolo" or (label == "persona" and detection["score"] < .45):
        return moving_in_box(mask, detection["box"])
    return True


def box_moved(first: list[float], current: list[float], distance: float = .03) -> bool:
    """Require a low-confidence person to travel, not just move inside one fixed box."""
    return (abs(first[0] + first[2] / 2 - current[0] - current[2] / 2) >= distance
            or abs(first[1] + first[3] / 2 - current[1] - current[3] / 2) >= distance)


def should_queue_frame(motion: bool, last_queued: int, now: int, idle_interval_ms: int = 1500,
                       still: bool = False, active: bool = False) -> bool:
    # A quiet full-frame motion gate must not make a distant person invisible:
    # any small change keeps the regular idle check. Only a perfectly still
    # image (nothing changed at all) waits for the slower safety check.
    if motion:
        return now - last_queued >= 333
    if active:
        return now - last_queued >= min(idle_interval_ms, ACTIVE_INTERVAL_MS)
    return now - last_queued >= (max(idle_interval_ms, STILL_INTERVAL_MS) if still else idle_interval_ms)


def motion_mask(gray: np.ndarray, background: np.ndarray) -> np.ndarray:
    """160x90 change mask; a light blur removes sensor noise, not small people."""
    return cv2.absdiff(gray, cv2.convertScaleAbs(background)) > 25


def micro_gray(frame: np.ndarray) -> np.ndarray:
    """320x180 without blur: a person far away is still a few pixels here."""
    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (320, 180), interpolation=cv2.INTER_AREA)


def micro_activity(gray: np.ndarray, previous: np.ndarray) -> tuple[np.ndarray, list[float] | None]:
    """Frame-to-frame change of small objects. Returns the change pooled to the
    160x90 motion grid and the box of the change, or None when nothing moved
    (single noisy pixels are eroded away; a global light change is ignored)."""
    diff = (cv2.absdiff(gray, previous) > 18).astype(np.uint8)
    diff = cv2.erode(diff, np.ones((2, 2), np.uint8))
    height, width = diff.shape
    pooled = diff.reshape(height // 2, 2, width // 2, 2).max(axis=(1, 3)).astype(bool)
    count = int(np.count_nonzero(diff))
    if count < 3 or count > diff.size * .5:
        return pooled, None
    ys, xs = np.nonzero(diff)
    x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    return pooled, [x0 / width, y0 / height, (x1 - x0) / width, (y1 - y0) / height]


def focus_box(box: list[float] | None) -> list[float] | None:
    """Zoom only on a localized change; a wide change gets the normal full frame."""
    return box if box is not None and box[2] * box[3] <= FOCUS_MAX_AREA else None


def small_gray(frame: np.ndarray) -> np.ndarray:
    return cv2.GaussianBlur(cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (160, 90),
                                       interpolation=cv2.INTER_AREA), (3, 3), 0)


class Detector:
    def __init__(self, path: Path):
        cores = os.cpu_count() or 2
        threads = max(1, min(4, cores - 1))
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        self.size = int(self.session.get_inputs()[0].shape[-1])
        self.device = f"CPU · ONNX Runtime · {threads} thread su {cores} core"
        cells = [(x, y, stride) for stride in (8, 16, 32)
                 for y in range(self.size // stride) for x in range(self.size // stride)]
        self.grid = np.asarray(cells, dtype=np.float32)
        self.cls = np.asarray(list(CLASSES), dtype=np.int32)
        self.canvas = np.empty((self.size, self.size, 3), dtype=np.uint8)
        self.tensor = np.empty((1, 3, self.size, self.size), dtype=np.float32)

    def infer(self, frame: np.ndarray) -> list[dict]:
        return self.analyze(frame, 0, 0, frame.shape[1], frame.shape[0], .0015)

    def analyze(self, frame: np.ndarray, sx: int, sy: int, sw: int, sh: int,
                min_area: float) -> list[dict]:
        """Run the model on one region; boxes come back in full-frame coordinates."""
        full_h, full_w = frame.shape[:2]
        region = frame[sy:sy + sh, sx:sx + sw]
        height, width = region.shape[:2]
        ratio = min(self.size / width, self.size / height)
        w, h = min(self.size, int(width * ratio)), min(self.size, int(height * ratio))
        canvas = self.canvas
        canvas.fill(114)
        canvas[:h, :w] = cv2.resize(region, (w, h), interpolation=cv2.INTER_LINEAR)
        np.copyto(self.tensor[0], canvas.transpose(2, 0, 1), casting="unsafe")
        output = self.session.run(None, {self.input_name: self.tensor})[0].reshape(-1, 85)
        cls = self.cls
        scores = output[:, 4:5] * output[:, 5 + cls]
        best = np.argmax(scores, axis=1)
        confidence = scores[np.arange(len(output)), best]
        indices = np.flatnonzero(confidence >= .35)
        detections = []
        for i in indices:
            row = output[i]
            gx, gy, stride = self.grid[i]
            cx, cy = (row[0] + gx) * stride / ratio, (row[1] + gy) * stride / ratio
            bw, bh = np.exp(np.clip(row[2:4], -10, 10)) * stride / ratio
            x, y = max(0.0, cx - bw / 2), max(0.0, cy - bh / 2)
            bw, bh = min(width - x, bw), min(height - y, bh)
            if bw * bh < full_w * full_h * min_area:
                continue
            x, y = x + sx, y + sy
            detections.append({"label": CLASSES[int(cls[best[i]])], "score": float(confidence[i]),
                               "cls": int(cls[best[i]]),
                               "box": [float(x / full_w), float(y / full_h), float(bw / full_w), float(bh / full_h)]})
        keep = []
        for det in sorted(detections, key=lambda item: item["score"], reverse=True):
            if not any(old["label"] == det["label"] and iou(old["box"], det["box"]) > .45 for old in keep):
                keep.append(det)
        return keep

    def crop(self, frame: np.ndarray, box: list[float]) -> list[dict]:
        """Second look: about 2.5x the box (at least 160 px) enlarged to the model input."""
        height, width = frame.shape[:2]
        cx, cy = (box[0] + box[2] / 2) * width, (box[1] + box[3] / 2) * height
        side = max(160.0, max(box[2] * width, box[3] * height) * 2.5)
        sw, sh = int(min(width, side)), int(min(height, side))
        sx = int(max(0, min(width - sw, cx - sw / 2)))
        sy = int(max(0, min(height - sh, cy - sh / 2)))
        return self.analyze(frame, sx, sy, sw, sh, 0.0)

    def verify(self, frame: np.ndarray, det: dict) -> dict | None:
        """What a small object really is from close up, or None if nothing convincing."""
        return pick_verified(det, self.crop(frame, det["box"]))


def pick_verified(det: dict, near: list[dict]) -> dict | None:
    near = sorted((d for d in near if iou(d["box"], det["box"]) > .25), key=lambda d: d["score"], reverse=True)
    if not near:
        return None
    best = near[0]
    # A close-up animal wins over an uncertain "person" (the cat at night).
    animal = next((d for d in near if d["label"] == "animale"), None)
    if animal and best["label"] == "persona" and animal["score"] >= best["score"] * .6:
        best = animal
    # A "vehicle" that from close up is a person (night, infrared, someone walking) is a person.
    person = next((d for d in near if d["label"] == "persona"), None)
    if person and det["label"] == "veicolo" and best["label"] == "veicolo" and person["score"] >= .45 \
            and (person["score"] >= best["score"] * .6 or tall(det["box"]) > .9):
        best = person
    return best if best["score"] >= (.6 if best["label"] == "persona" else .4) else None


def tall(box: list[float], frame_ratio: float = 16 / 9) -> float:
    """Height/width of the box in pixels (a standing person is about 2, a car well below 1)."""
    return box[3] / max(1e-6, box[2] * frame_ratio)


def covered(inner: list[float], outer: list[float]) -> float:
    """How much of [inner] lies inside [outer] (0..1)."""
    x1, y1 = max(inner[0], outer[0]), max(inner[1], outer[1])
    x2, y2 = min(inner[0] + inner[2], outer[0] + outer[2]), min(inner[1] + inner[3], outer[1] + outer[3])
    area = inner[2] * inner[3]
    return max(0.0, x2 - x1) * max(0.0, y2 - y1) / area if area > 0 else 0.0


def prefer_people(detections: list[dict]) -> list[dict]:
    """Una persona non diventa mai un veicolo. Di notte (infrarosso) il modello piccolo vede spesso la stessa
    persona anche come auto/moto/bici: il "veicolo" sopra una persona si scarta. Bici e moto sopra una persona
    sono la persona che le guida."""
    people = [d for d in detections if d["label"] == "persona"]
    if not people:
        return detections
    out = []
    for det in detections:
        if det["label"] == "veicolo":
            drop = False
            for person in people:
                overlap = iou(det["box"], person["box"])
                if det.get("cls") in (1, 3) and (overlap > .2 or covered(person["box"], det["box"]) > .5):
                    drop = True
                elif overlap > .45 and tall(det["box"]) > .9:
                    drop = True
                elif covered(det["box"], person["box"]) > .7:
                    drop = True              # "veicolo" piccolo dentro una persona: è un pezzo della persona
                if drop:
                    break
            if drop:
                continue
        out.append(det)
    return out


def remember(memory: dict, label: str, detections: list[dict], at: int) -> None:
    """Objects seen in the same place are the same object: when, how long, how often."""
    seen = memory.setdefault(label, [])
    for det in detections:
        item = next((s for s in seen if iou(s["box"], det["box"]) > .7), None)
        if item is None:
            seen.append({"box": det["box"], "first": at, "last": at, "count": 1})
        else:
            item["last"] = at
            item["count"] += 1
    # Forget after 10 minutes, or 6 hours for objects that were still for long (parked car).
    seen[:] = [s for s in seen if at - s["last"] <= (6 * 3600000 if s["last"] - s["first"] > 20000 else 600000)][-30:]


def parked(memory: dict, label: str, box: list[float]) -> bool:
    """A vehicle still in the same place for 20 s never opens an event (people always can)."""
    return label == "veicolo" and any(s["count"] >= 5 and s["last"] - s["first"] > 20000
                                      and iou(s["box"], box) > .6 for s in memory.get(label, []))


def vehicle_travelled(first: list[float], box: list[float]) -> bool:
    """Require both edges to shift together, or a substantial approach in depth."""
    for axis, floor in ((0, .013), (1, .019)):
        size = min(first[axis+2], box[axis+2])
        threshold = max(floor, size * .12)
        a = box[axis] - first[axis]
        b = a + box[axis+2] - first[axis+2]
        if a*b > 0 and min(abs(a), abs(b)) >= threshold * .5 and abs(a+b) >= 2*threshold:
            return True
    # Driving towards the lens can keep the centre in the same position.
    ratios = [box[i] / max(first[i], 1e-6) for i in (2, 3)]
    return min(ratios) > 1.24 or max(ratios) < .8


def moving_vehicles(memory: dict, candidates: list[dict], at: int) -> dict[int, dict]:
    """Associate each car with at most one earlier box, independent of confidence."""
    previous = [p for p in memory.get("positions", []) if 0 < at - p["at"] <= 6000]
    links = []
    for i, det in enumerate(candidates):
        for j, p in enumerate(previous):
            a, b = p["last"], det["box"]
            if any(min(a[k], b[k]) < .52 * max(a[k], b[k]) for k in (2, 3)):
                continue
            overlap = iou(a, b)
            if overlap >= .07:
                links.append((overlap, i, j))
    assigned, used = {}, set()
    for _, i, j in sorted(links, reverse=True):
        if i not in assigned and j not in used:
            assigned[i] = previous[j]
            used.add(j)
    moving, current = {}, []
    for i, det in enumerate(candidates):
        box = det["box"]
        old = assigned.get(i)
        origin, since = box, at
        if old is not None and at - old["since"] <= 12000:
            origin, since = old["origin"], old["since"]
            if vehicle_travelled(origin, box):
                moving[id(det)] = old
                origin, since = box, at
        current.append({"at": at, "last": box, "since": since, "origin": origin})
    # Keep unmatched boxes across a missed inference, never across zone resets.
    memory["positions"] = (current + [p for j, p in enumerate(previous) if j not in used])[:30]
    return moving


def zone_points(zone):
    if not zone or isinstance(zone[0], list):
        return zone
    l, t, r, b = zone
    return [[l, t], [r, t], [r, b], [l, b]]


def zone_bounds(zone):
    # Older viewers use the four numbers solely to count configured cameras.
    if not zone or not isinstance(zone[0], list):
        return zone
    xs, ys = zip(*zone)
    return [min(xs), min(ys), max(xs), max(ys)]


def validate_zone(zone):
    if zone is None:
        return None

    def valid(n):
        return type(n) in (int, float) and 0 <= n <= 1

    if not isinstance(zone, list):
        raise ValueError("Zona non valida")
    if len(zone) == 4 and all(valid(n) for n in zone):
        l, t, r, b = zone
        if l >= r or t >= b:
            raise ValueError("Disegna una zona valida")
        return zone
    if not 3 <= len(zone) <= 32 or not all(isinstance(p, list) and len(p) == 2 and
                                             all(valid(v) for v in p) for p in zone):
        raise ValueError("Usa da 3 a 32 punti sull’immagine")
    if len(set(map(tuple, zone))) != len(zone):
        raise ValueError("Separa i punti sovrapposti")

    def side(a, b, c):
        return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])

    edges = list(zip(zone, zone[1:] + zone[:1]))
    for i, (a, b) in enumerate(edges):
        for c, d in edges[i+1:]:
            if b == c or d == a:
                continue
            if any(max(a[k], b[k]) < min(c[k], d[k]) or max(c[k], d[k]) < min(a[k], b[k]) for k in (0, 1)):
                continue
            if side(a,b,c)*side(a,b,d) <= 0 and side(c,d,a)*side(c,d,b) <= 0:
                raise ValueError("I lati si incrociano. Sposta un punto o annulla l’ultima modifica")
    if cv2.contourArea(np.asarray(zone, dtype=np.float32)) < .00001:
        raise ValueError("Zona troppo piccola")
    return zone


ZONE_HELPER = "input_boolean.eac_vision_solo_zone_ai"


def in_zone(zone, det, *, margin=0.0):
    if not zone:
        return True
    x, y, w, h = det["box"]
    # Ground contact in normalized full-frame coordinates, including zoom checks.
    point = (float(x + w / 2), float(min(1., y + h)))
    return cv2.pointPolygonTest(np.asarray(zone_points(zone), dtype=np.float32),
                                point, margin > 0) >= margin


class VisionAI:
    reconcile_interval = 5

    def __init__(self, vision):
        self.vision = vision
        self.config_path = core.DATA / "ai.json"
        try:
            self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.config = {}
        self.config.setdefault("enabled", True)
        old_default_limit = self.config.get("max_cameras") == 4
        # The detector is sequential and already downsizes each frame. Keep all configured
        # cameras eligible by default; users can still lower this limit from the AI settings.
        self.config.setdefault("max_cameras", 16)
        # Migrate installations created before all-camera AI was the default. The user can
        # still lower the value afterwards from the settings panel.
        if old_default_limit:
            self.config["max_cameras"] = 16
            core.atomic_json(self.config_path, self.config)
        self.config.setdefault("cams", {})
        self.config.setdefault("notify", {})
        self.config.setdefault("zones_only", False)
        for settings in self.config["cams"].values():
            settings.pop("zone_enabled", None)
        self.sensor_sync = asyncio.Event()
        self.sensor_sent = {}
        self.zone_sync = asyncio.Event()
        self.zone_pending = False
        self.zone_linked = False
        self.detector = None
        self.last_error = ""
        self.queued = {}
        self.decoder_progress = {}
        self.log_lock = asyncio.Lock()
        self.pending_since = self.beat = time.monotonic()
        self.fps = self.restarts = 0
        self.observed_since = time.monotonic()
        self.samples = self.gaps = 0
        self.previous_counts = {}
        self.status_text = "Avvio del modello AI…"
        self.rev = 1
        self.change = asyncio.Event()
        self.pending: dict[str, tuple[np.ndarray, np.ndarray, int, bool]] = {}
        self.focus: dict[str, list[float] | None] = {}
        self.watchers: dict[str, asyncio.Task] = {}
        self.watch_inputs: dict[str, str] = {}
        self.low_streams: dict[str, str] = {}
        self.preview_frames = {}
        self.preview_locks = {}
        self.preview_cache = {}
        self.low_retry_at: dict[str, float] = {}
        self.low_relay = None
        self.tasks: list[asyncio.Task] = []
        self.runtime: dict[str, dict] = {}
        self.recent: list[dict] = []
        self.zone_recent: list[dict] = []
        self.event_root = core.DATA / "ai_events"
        self.alert_file = core.DATA / "alerts.sqlite3"
        self.alert_wake = asyncio.Event()
        self.alert_ready = False
        self.alert_gc = 0.0
        self.inferences = 0
        self.avg_ms = 0.0
        self.last_notify: dict[tuple[str, str, str], float] = {}
        self.recent_sig: tuple = ()
        self.stats_changed = 0.0
        self.second_looks = 0
        self.hw_ok: dict[str, bool] = {}
        self.was_offline: set[str] = set()
        self._load_recent()

    def cam_config(self, cid: str) -> dict:
        cam = self.config["cams"].setdefault(cid, {})
        for name, default in (("detect", True), ("sensitivity", 1), ("idle_interval_ms", 1500), ("persona", True),
                              ("veicolo", True), ("animale", True)):
            cam.setdefault(name, default)
        return cam

    def save(self):
        core.atomic_json(self.config_path, self.config)

    def changed(self):
        self.rev += 1
        self.change.set()
        self.change = asyncio.Event()

    async def start(self):
        cv2.setNumThreads(1)
        self.tasks = [asyncio.create_task(self.supervise())]
        if self.vision.token:
            self.tasks.append(asyncio.create_task(self.sync_zone_helper()))
            self.tasks.append(asyncio.create_task(self.guard(self.sync_sensors)))
            self.tasks.append(asyncio.create_task(self.guard(lambda: centre.monitor(self))))
            self.tasks.append(asyncio.create_task(self.guard(self.dispatch_alerts)))
        for fn in (self.reconcile, self.cleanup, self.optimize_sources, self.diagnostics):
            self.tasks.append(asyncio.create_task(self.guard(fn)))

    async def create_zone_helper(self):
        async with self.vision.session.ws_connect(core.HA_WS, heartbeat=20) as ws:
            await ws.receive_json(timeout=10)
            await ws.send_json({"type": "auth", "access_token": self.vision.token})
            if (await ws.receive_json(timeout=10)).get("type") != "auth_ok":
                raise RuntimeError("Autorizzazione HA")
            await ws.send_json({"id": 1, "type": "input_boolean/create",
                                "name": "EAC Vision Solo zone AI", "icon": "mdi:vector-square"})
            if not (await ws.receive_json(timeout=10)).get("success"):
                raise RuntimeError("Creazione interruttore HA non riuscita")

    async def sync_zone_helper(self):
        # The input_boolean is restored by HA. A local change made offline wins
        # on reconnect. State events wake this task, with polling as a fallback.
        headers = {"Authorization": "Bearer " + self.vision.token}
        retry_create = 0
        while True:
            self.zone_sync.clear()
            delay = 30
            try:
                async with self.vision.session.get(core.HA_REST + "/states/" + ZONE_HELPER, headers=headers) as res:
                    if res.status == 404 and time.monotonic() >= retry_create:
                        retry_create = time.monotonic() + 300
                        await self.create_zone_helper()
                        self.zone_pending = True
                        continue
                    res.raise_for_status()
                    state = (await res.json())["state"]
                if state not in ("on", "off"):
                    raise RuntimeError("Interruttore non disponibile")
                if self.zone_pending:
                    target = self.config["zones_only"]
                    if target != (state == "on"):
                        service = "turn_on" if target else "turn_off"
                        async with self.vision.session.post(core.HA_REST + "/services/input_boolean/" + service,
                                headers=headers, json={"entity_id": ZONE_HELPER}) as response:
                            response.raise_for_status()
                        if target != self.config["zones_only"]:
                            continue
                    self.zone_pending = False
                else:
                    self.set_zones(state == "on", from_ha=True)
                self.zone_linked = True
            except Exception as exc:
                if self.zone_linked or retry_create == 0:
                    print("EAC Vision: interruttore zone HA:", type(exc).__name__, flush=True)
                self.zone_linked = False
                delay = 10
            try:
                await asyncio.wait_for(self.zone_sync.wait(), delay)
            except asyncio.TimeoutError:
                pass

    async def guard(self, fn):
        while True:
            try:
                await fn()
            except Exception as exc:
                self.last_error = fn.__name__ + ": " + type(exc).__name__
                await self.log_health(self.last_error)
            await asyncio.sleep(5)

    async def supervise(self):
        failures = 0
        while True:
            engine = Engine()
            task = None
            started = time.monotonic()
            try:
                await engine.open()
                self.detector = engine
                self.status_text = "AI attiva: " + engine.device
                self.changed()
                self.beat = time.monotonic()
                task = asyncio.create_task(self.worker())
                while True:
                    await asyncio.sleep(2)
                    now = time.monotonic()
                    if task.done():
                        task.result()
                        raise RuntimeError("worker stopped")
                    if engine.proc.returncode is not None:
                        raise ChildProcessError(engine.proc.returncode)
                    if now - self.beat > 35:
                        raise TimeoutError("heartbeat")
                    if self.pending and now - max(started, engine.last_ok, self.pending_since) > 40:
                        raise TimeoutError("no inference")
                    if engine.last_ok > started + 120:
                        failures = 0
            except Exception as exc:
                failures += 1
                self.restarts += 1
                reason = type(exc).__name__
                if isinstance(exc, (TimeoutError, ChildProcessError)):
                    reason += " " + str(exc)[:60]
                self.last_error = reason
                self.status_text = "Ripristino AI: " + reason
                print(self.status_text, flush=True)
                self.changed()
            finally:
                self.detector = None
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await engine.close()
                self.pending.clear()
                self.focus.clear()
                self.queued.clear()
            await self.log_health(reason)
            await asyncio.sleep(min(60, 2 ** min(failures, 6)))

    async def log_health(self, reason):
        data = dict(at=time.time(), samples=self.samples, gaps=self.gaps, reason=reason, status=self.status_text,
                    restarts=self.restarts, error=self.last_error, pending=len(self.pending),
                    heartbeat_age=round(time.monotonic()-self.beat, 2),
                    fps=self.fps, inferences=self.inferences, ms=self.avg_ms,
                    tasks=len(asyncio.all_tasks()), free_mb=core.memory_available_mb(),
                    cameras={c: [r.get(k) for k in ('frames','last_frame','inferences','last_infer','error')]
                             for c,r in self.runtime.items()})
        async with self.log_lock:
            await asyncio.to_thread(journal, core.DATA/'ai-health.jsonl', data)

    async def diagnostics(self):
        previous, count = time.monotonic(), self.inferences
        while True:
            await asyncio.sleep(60)
            now = time.monotonic()
            self.fps = round((self.inferences-count)/(now-previous), 3)
            current = {cid: self.runtime.get(cid, {}).get("inferences", 0)
                       for cid, cam in self.vision.configured()
                       if self.config["enabled"] and self.cam_config(cid)["detect"]}
            stalled = [cid for cid, total in current.items() if self.previous_counts.get(cid) == total]
            self.samples += 1
            if stalled or now - previous > 90 or not current:
                self.gaps += 1
                await self.log_health("no progress: " + ",".join(stalled) if stalled else "missing sample or no cameras")
            self.previous_counts = current
            previous, count = now, self.inferences
            await self.log_health("sample")

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        for task in self.watchers.values():
            task.cancel()
        await asyncio.gather(*self.tasks, *self.watchers.values(), return_exceptions=True)
        self.watchers.clear()
        if self.sensor_sent and self.vision.session:
            try:
                await asyncio.wait_for(self.write_sensors(stopping=True), 4)
            except Exception:
                pass

    def online(self) -> dict[str, bool | None]:
        """Stato delle telecamere visto dal registratore (False = staccata, None = non registrata)."""
        return {cid: self.vision.camera_online(cid, cam) for cid, cam in self.vision.configured()}

    async def reconcile(self):
        while True:
            if self.low_relay is not self.vision.relay:
                self.low_relay = self.vision.relay
                self.low_streams.clear()
                self.low_retry_at.clear()
            online = self.online()
            # A stalled main recording must not interrupt a working AI decoder.
            # The decoder already retires its own low stream on a real input error.
            for cid in self.watchers:
                last = self.runtime.get(cid, {}).get("last_frame", 0)
                if last and 0 <= time.time() * 1000 - last < 15000:
                    online[cid] = True
            for cid, state in online.items():
                if state is not True:
                    self.was_offline.add(cid)
                elif cid in self.was_offline:
                    # tornata online: si riparte puliti (decoder GPU e profilo leggero da riprovare subito)
                    self.was_offline.discard(cid)
                    self.low_retry_at.pop(cid, None)
                    self.hw_ok.pop(cid, None)
                    if self.runtime.get(cid):
                        self.runtime[cid]["error"] = ""
            enough_memory = (core.memory_available_mb() or 9999) >= 768
            ready = self.config["enabled"] and self.detector and self.vision.relay and self.vision.relay.returncode is None and enough_memory
            # una telecamera staccata non apre né occupa un posto tra le telecamere analizzate
            wanted = [cid for cid, _ in self.vision.configured()
                      if self.cam_config(cid)["detect"] and online.get(cid) is not False
                      and getattr(self.vision,"speaker_pause",{}).get(cid,0) <= time.monotonic()][:int(self.config["max_cameras"])] if ready else []
            for cid in list(self.watchers):
                # If frames stop or keep arriving without ever being queued, recycle this decoder.
                count = self.runtime.get(cid, {}).get("inferences", 0)
                previous, since = self.decoder_progress.get(cid, (count, time.monotonic()))
                if count != previous:
                    since = time.monotonic()
                self.decoder_progress[cid] = (count, since)
                stale = (time.monotonic()-since > 90 and cid in wanted and cid not in self.pending)
                if stale:
                    self.last_error = "decoder stalled " + cid
                    self.hw_ok[cid] = False
                    await self.log_health(self.last_error)
                selected = self.low_streams.get(cid, cid)
                if stale or cid not in wanted or self.watchers[cid].done() or self.watch_inputs.get(cid) != selected:
                    task = self.watchers[cid]
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    self.decoder_progress.pop(cid, None)
                    self.watchers.pop(cid, None)
                    self.watch_inputs.pop(cid, None)
                    self.pending.pop(cid, None)
                    self.focus.pop(cid, None)
                    self.queued.pop(cid, None)
                    if online.get(cid) is False and self.runtime.get(cid, {}).get("error"):
                        self.runtime[cid]["error"] = ""
                        self.changed()
            for cid in wanted:
                if cid not in self.watchers:
                    selected = self.low_streams.get(cid, cid)
                    self.watch_inputs[cid] = selected
                    self.watchers[cid] = asyncio.create_task(self.watch(cid, selected))
            if self.detector and not enough_memory:
                self.status_text = "AI sospesa: meno di 768 MB liberi"
            elif self.detector and self.status_text.startswith("AI sospesa"):
                self.status_text = "AI attiva: " + self.detector.device
            await asyncio.sleep(self.reconcile_interval)

    async def optimize_sources(self) -> None:
        """Try a camera's smaller ONVIF profile without touching live or H24 recording."""
        while True:
            relay = self.vision.relay
            if (self.config["enabled"] and self.detector and self.vision.session and relay
                    and relay.returncode is None):
                ids = [cid for cid, cam in self.vision.configured()
                       if self.cam_config(cid)["detect"] and self.vision.camera_online(cid, cam) is not False]
                for cid in ids[:int(self.config["max_cameras"])]:
                    if getattr(self.vision,"speaker_pause",{}).get(cid,0)>time.monotonic():
                        continue
                    if cid in self.low_streams or time.monotonic() < self.low_retry_at.get(cid, 0):
                        continue
                    self.low_retry_at[cid] = time.monotonic() + 3600
                    try:
                        await self.try_low_stream(cid)
                    except (OSError, ValueError, TypeError, asyncio.TimeoutError, aiohttp.ClientError):
                        pass
            await asyncio.sleep(30)

    async def try_low_stream(self, cid: str) -> None:
        source = self.vision.sources.get(cid, "")
        base = urlsplit(source)
        if base.scheme != "onvif":
            return
        base_url = urlunsplit((base.scheme, base.netloc, base.path, "", ""))
        timeout = aiohttp.ClientTimeout(total=8)
        async with self.vision.session.get(core.GO_API + "/api/onvif", params={"src": base_url}, timeout=timeout) as response:
            if response.status != 200:
                return
            candidates = substream_sources(source, await response.json())
        name = "ai_" + cid
        probe = str(Path(core.FFMPEG).with_name("ffprobe"))
        if not Path(probe).is_file():
            return
        for candidate in candidates[:4]:
            async with self.vision.session.put(core.GO_API + "/api/streams",
                    params={"name": name, "src": candidate + "#backchannel=0"}, timeout=timeout) as response:
                if response.status not in (200, 201, 204):
                    continue
            proc = await asyncio.create_subprocess_exec(probe, "-v", "error", "-rtsp_transport", "tcp",
                "-i", core.GO_RTSP + "/" + name + "?video", "-select_streams", "v:0",
                "-show_entries", "stream=width,height", "-of", "json",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), 12)
            except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
                proc.kill()
                await proc.wait()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                continue
            if proc.returncode:
                continue
            streams = json.loads(output).get("streams", [])
            if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
                continue
            width, height = int(streams[0].get("width", 0)), int(streams[0].get("height", 0))
            if width >= 640 and height >= 360 and width * height <= 1280 * 720:
                self.low_streams[cid] = name
                controls = getattr(self.vision, "controls", None)
                if controls and hasattr(controls, "speaker_alts"):
                    controls.speaker_alts[cid] = (source, candidate)
                    if not controls.talk_codec(cid):
                        controls.reset_speaker(cid)
                self.changed()
                return

    async def preview_jpeg(self, cid: str) -> bytes | None:
        # Reuse the read-only, already decoded image. Encode it only on demand,
        # at most once per frame across all viewers, off the recorder event loop.
        if cid not in self.preview_frames:
            return None
        async with self.preview_locks.setdefault(cid, asyncio.Lock()):
            current = self.preview_frames.get(cid)
            if current is None or time.monotonic() - current[0] > 1.25:
                return None
            stamp, image = current
            cached = self.preview_cache.get(cid)
            if cached and cached[0] == stamp:
                return cached[1]
            try:
                ok, encoded = await asyncio.to_thread(cv2.imencode, ".jpg", image,
                                                      [cv2.IMWRITE_JPEG_QUALITY, 78])
            except cv2.error:
                return None
            if not ok or cid not in self.preview_frames or time.monotonic() - stamp > 1.25:
                return None
            data = encoded.tobytes()
            self.preview_cache[cid] = (stamp, data)
            return data

    async def watch(self, cid: str, stream_name: str):
        runtime = self.runtime.setdefault(cid, {"motion": False, "counts": dict.fromkeys(LABELS, 0),
                                               "tracks": {}, "error": "", "watching": False, "last_infer": 0,
                                               "motion_until": 0, "last_queued": 0, "frames": 0,
                                               "inferences": 0, "last_frame": 0})
        runtime.setdefault("activity_until", 0)
        runtime.setdefault("last_activity", 0)
        runtime.setdefault("focus_looks", 0)
        runtime.setdefault("last_full", 0)
        frame_size = 640 * 360 * 3
        while True:
            proc = None
            stderr_task = None
            error_chunks: list[str] = []
            hw = self.hw_ok.get(cid, True)
            got_frame = False
            try:
                proc = await asyncio.create_subprocess_exec(*ai_ffmpeg_args(core.GO_RTSP + "/" + stream_name + "?video", hw), stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
                stderr_task = asyncio.create_task(collect_ffmpeg_errors(proc.stderr, error_chunks))
                background = None
                previous = None
                while True:
                    raw = await asyncio.wait_for(proc.stdout.readexactly(frame_size), timeout=15)
                    frame = np.frombuffer(raw, np.uint8).reshape(360, 640, 3)
                    self.preview_frames[cid] = (time.monotonic(), frame)
                    now = int(time.time() * 1000)
                    runtime["frames"] += 1
                    runtime["last_frame"] = now
                    if not got_frame:
                        got_frame = True
                        runtime["decode"] = "GPU (VA-API)" if hw and hw_decode_args() else "CPU"
                    if not runtime["watching"]:
                        runtime["watching"] = True
                        runtime["error"] = ""
                        self.changed()
                    gray = small_gray(frame)
                    fine = micro_gray(frame)
                    if background is None:
                        background = gray.astype(np.float32)
                        previous = fine
                        continue
                    mask = motion_mask(gray, background)
                    micro, micro_box = micro_activity(fine, previous)
                    previous = fine
                    if micro_box is not None:
                        runtime["activity_until"] = now + ACTIVITY_HOLD_MS
                        runtime["last_activity"] = now
                        mask = mask | micro
                    cv2.accumulateWeighted(gray, background, .08)
                    sensitivity = int(self.cam_config(cid)["sensitivity"])
                    area = (.008, .003, .001)[sensitivity]
                    fraction = np.count_nonzero(mask) / mask.size
                    if area < fraction < .85:
                        runtime["motion_until"] = now + 3000
                    elif fraction >= .85:
                        # Cambio di quasi tutta l'immagine: luce/infrarosso che si regola, ma anche una persona
                        # proprio davanti alla camera. Non è "movimento", però si guarda spesso per 2 s.
                        runtime["activity_until"] = now + ACTIVITY_HOLD_MS
                        runtime["last_activity"] = now
                    motion = now < runtime["motion_until"]
                    if motion != runtime["motion"]:
                        runtime["motion"] = motion
                        self.changed()
                    active = now < runtime["activity_until"]
                    still = (now - runtime["last_activity"] >= STILL_AFTER_MS and fraction < STILL_FRACTION
                             and not runtime["tracks"])
                    if should_queue_frame(motion, runtime["last_queued"], now,
                                          int(self.cam_config(cid)["idle_interval_ms"]),
                                          still=still, active=active):
                        self.focus[cid] = None if motion else focus_box(micro_box)
                        if not self.pending:
                            self.pending_since = time.monotonic()
                        self.queued.setdefault(cid, time.monotonic())
                        self.pending[cid] = (frame.copy(), mask, now, not motion and micro_box is None)
                        runtime["last_queued"] = now
            except asyncio.CancelledError:
                raise
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
                if isinstance(exc, asyncio.IncompleteReadError) and proc:
                    await reap(proc)
                    runtime["error"] = ffmpeg_error("".join(error_chunks), proc.returncode)
                else:
                    runtime["error"] = "Video AI: " + type(exc).__name__
                runtime["watching"] = False
                runtime["motion"] = False
                self.changed()
                if hw and not got_frame and hw_decode_args():
                    # The GPU could not decode this camera: retry at once on CPU.
                    self.hw_ok[cid] = False
                    continue
                if stream_name != cid:
                    self.low_streams.pop(cid, None)
                    self.low_retry_at[cid] = time.monotonic() + 3600
                    return
            finally:
                self.preview_frames.pop(cid, None)
                self.preview_cache.pop(cid, None)
                self.preview_locks.pop(cid, None)
                if proc:
                    await reap(proc)
                if stderr_task:
                    await asyncio.gather(stderr_task, return_exceptions=True)
            await asyncio.sleep(10)

    def priority(self, cid: str) -> int:
        """0: c'è un possibile oggetto da confermare; 1: movimento; 2: controllo a scena calma."""
        runtime = self.runtime.get(cid, {})
        # (al massimo qualche analisi di fila: un falso oggetto fisso non deve togliere il turno alle altre camere)
        if any(t.get("event") is None and 1 <= t.get("hits", 0) < 4 for t in runtime.get("tracks", {}).values()):
            return 0
        item = self.pending.get(cid)
        return 2 if item is None or item[3] else 1

    def next_pending(self) -> str | None:
        """La camera da analizzare ora: prima chi ha un oggetto da confermare (la seconda conferma arriva
        in mezzo secondo invece che dopo il giro di tutte le camere), poi il movimento, poi le altre; a pari
        livello l'immagine in attesa da più tempo."""
        if not self.pending:
            return None
        now = time.monotonic()
        return min(self.pending, key=lambda c: (
            -1 if now-self.queued.get(c, now) > 4 else self.priority(c),
            self.queued.get(c, self.pending[c][2])))

    async def worker(self):
        while True:
            self.beat = time.monotonic()
            if not self.pending:
                await asyncio.sleep(.2)
            for _ in range(len(self.pending)):
                cid = self.next_pending()
                if cid is None:
                    break
                self.beat = time.monotonic()
                self.queued.pop(cid, None)
                item = self.pending.pop(cid, None)
                if item is None:
                    continue
                frame, mask, at, idle = item
                zone_revision = self.runtime[cid].get("zone_revision", 0)
                focus = self.focus.pop(cid, None)
                runtime = self.runtime[cid]
                full_due = at - runtime.get("last_full", 0) >= int(self.cam_config(cid)["idle_interval_ms"])
                start = time.monotonic()
                try:
                    if focus is not None and not full_due:
                        # Small far change (someone past the gate): zoom on that area.
                        detections = await self.detector.call("crop", frame, focus)
                        runtime["focus_looks"] = runtime.get("focus_looks", 0) + 1
                    else:
                        detections = await self.detector.call("infer", frame)
                        runtime["last_full"] = at
                except Exception:
                    runtime["error"] = "Inferenza interrotta"
                    raise
                ms = (time.monotonic() - start) * 1000
                self.avg_ms = ms if not self.avg_ms else self.avg_ms * .95 + ms * .05
                self.inferences += 1
                runtime["last_infer"] = at
                if runtime.get("error") == "Inferenza interrotta":
                    runtime["error"] = ""
                runtime["inferences"] += 1
                try:
                    if runtime.get("zone_revision", 0) != zone_revision:
                        continue
                    steps = self._tracking(cid, frame, mask, at, detections, idle=idle)
                    best = next(steps, None)
                    while best is not None:
                        self.second_looks += 1
                        seen = await self.detector.call("verify", frame, best)
                        try:
                            best = steps.send(seen)
                        except StopIteration:
                            break
                except (TimeoutError, EOFError, ConnectionError, json.JSONDecodeError):
                    raise
                except Exception as exc:
                    runtime["error"] = "Evento AI: " + type(exc).__name__
                    self.status_text = "Errore evento AI: " + type(exc).__name__
                    print("EAC Vision AI: evento: " + repr(exc)[:240], flush=True)
                    self.changed()
                if time.monotonic() - self.stats_changed > 2:
                    # Counters (analyses, ms) reach the dashboard every 2 s at most.
                    self.stats_changed = time.monotonic()
                    self.changed()
            try:
                self.expire()
            except Exception as exc:
                self.status_text = "Errore archivio eventi AI: " + type(exc).__name__
                print("EAC Vision AI: archivio eventi: " + repr(exc)[:240], flush=True)
                self.changed()

    def second_look(self, frame: np.ndarray, det: dict) -> dict | None:
        """Zoomed check of a small object; without a model the detection stands."""
        if self.detector is None or frame is None or frame.size == 0:
            return det
        self.second_looks += 1
        try:
            return self.detector.verify(frame, det)
        except Exception:
            return det

    def follow(self, cid, frame, mask, at, detections, idle=False):
        # Offline analysis uses the same tracker with a local detector.
        steps = self._tracking(cid, frame, mask, at, detections, idle)
        best = next(steps, None)
        while best is not None:
            try:
                best = steps.send(self.second_look(frame, best))
            except StopIteration:
                break

    def _tracking(self, cid: str, frame: np.ndarray, mask: np.ndarray, at: int,
               detections: list[dict], idle: bool = False):
        runtime = self.runtime[cid]
        tracks = runtime["tracks"]
        memory = runtime.setdefault("static", {})
        cfg = self.cam_config(cid)
        shift = (-.1, 0, .1)[int(cfg["sensitivity"])]
        changed = False
        zone = centre.zone(self, cfg)
        if not centre.allowed(self, cid):
            detections = []
        detections = prefer_people([d for d in detections if in_zone(zone, d)])
        # A detection over an event already running of another kind (the cat that
        # sometimes "looks like" a person) belongs to that event.
        used: set[int] = set()
        absorbed = dict.fromkeys(LABELS, 0)
        for other_label, other in list(tracks.items()):
            if not other["event"] or not other.get("last_box"):
                continue
            for index, det in enumerate(detections):
                # ... ma una persona non viene mai assorbita da un evento veicolo (chi scende dall'auto, chi
                # passa davanti alla macchina): resta un evento persona a sé.
                if (index not in used and det["label"] != other_label
                        and not (det["label"] == "persona" and other_label == "veicolo")
                        and iou(det["box"], other["last_box"]) > .3):
                    used.add(index)
                    other["last"] = at
                    absorbed[other_label] += 1
        for label in LABELS:
            # Person detection is deliberately a little more permissive: the
            # two-frame tracker and the second look still filter false positives.
            minimum = (.46 if label in {"persona", "animale"} else .50) - shift
            candidates = [d for index, d in enumerate(detections) if index not in used and d["label"] == label
                          and cfg[label] and d["score"] >= minimum]
            if label == "veicolo":
                # Learn parked cars even on idle checks and before filtering local motion.
                remember(memory, label, candidates, at)
                travelling = moving_vehicles(memory, candidates, at)
            matches = [d for d in candidates if relevant_motion(label, d, mask)]
            if label == "veicolo":
                # A higher scoring parked car must not steal a passing car's snapshot.
                driving = [d for d in matches if id(d) in travelling]
                if driving:
                    matches = driving
                elif tracks.get(label, {}).get("event"):
                    matches = []  # reflections cannot extend an existing event
            count = len(matches) + absorbed[label]
            if runtime["counts"][label] != count:
                runtime["counts"][label] = count
                changed = True
            if not matches:
                continue
            if label != "veicolo":
                remember(memory, label, matches, at)
            track = tracks.get(label)
            if track and track["event"] is None and at < track.get("reject_until", 0):
                continue  # just rejected by the second look: not looked at again right away
            if not track or track["event"] is None:
                if label == "veicolo":
                    matches = [d for d in matches if id(d) in travelling or not parked(memory, label, d["box"])]
                if not matches:
                    continue
            # Reuse the existing 160x90 mask. A fixed high-score object must
            # not hide someone else entering the scene.
            if label == "persona":
                local = [d for d in matches if moving_in_box(mask, d["box"])]
                best = max(local or matches, key=lambda d: d["score"])
                local_motion = bool(local)
                # Large, slow people may already have stopped between samples.
                # Preserve the existing short motion hold for them only when
                # there is no competing movement elsewhere in this frame.
                paused_close = (not local_motion and best["box"][3] >= .50
                                and not mask.any())
            else:
                best = max(matches, key=lambda d: d["score"])
                local_motion = True
                paused_close = False
            if not track:
                track = {"hits": 0, "first": at, "last": at, "event": None,
                         "origin_box": best["box"], "moved": False, "motion_seen": False}
                tracks[label] = track
            if track["event"] is None:
                # Keep local evidence through a pause, but never combine hits
                # from unrelated stationary boxes on opposite sides of the frame.
                if (label == "persona" and track["hits"] and not local_motion
                        and iou(track["last_box"], best["box"]) == 0):
                    track.update(hits=0, first=at, origin_box=best["box"],
                                 moved=False, motion_seen=False)
                # Conferme ravvicinate rispetto all'ultima vista (non all'inizio): con tante camere sullo stesso
                # processore una camera può essere analizzata ogni 2-3 s e la seconda conferma arrivava tardi.
                if label == "veicolo" and id(best) in travelling:
                    # The linked earlier box may come from an idle check. A car
                    # pulling away need not be visible for another two frames.
                    prior = travelling[id(best)]
                    track.update(hits=1, first=prior["at"], origin_box=prior["origin"],
                                 moved=True, motion_seen=False)
                elif at - track["last"] > 6000 or at - track["first"] > 15000:
                    track.update(hits=0, first=at, origin_box=best["box"],
                                 moved=False, motion_seen=False)
                track["hits"] += 1
                track["moved"] = track["moved"] or box_moved(track["origin_box"], best["box"])
                track["motion_seen"] = track["motion_seen"] or (not idle and (local_motion or paused_close))
            track["last"] = at
            track["last_box"] = best["box"]
            # Persona evidente (alta confidenza e movimento proprio nel riquadro): evento subito, senza aspettare
            # la seconda analisi (la persona vicina che passa in 2 secondi davanti alla camera).
            clear_person = label == "persona" and best["score"] >= .70 and not idle and local_motion
            # A railing can hide the feet of a passer-by. Within a narrow
            # boundary band use the regular two observations, never a new inference.
            if clear_person and zone and track["event"] is None and track["hits"] == 1:
                clear_person = in_zone(zone, best, margin=min(.012, best["box"][2] * .18))
            if (track["event"] is None and (track["hits"] >= 2 or clear_person)
                    and (track["motion_seen"] or track["moved"])
                    # Still verify tall objects that may actually be people at night.
                    and (label != "veicolo" or id(best) in travelling or tall(best["box"]) > .9)
                    # A low-confidence person must either be clearly classified
                    # or move between boxes; this keeps the fan false-positive
                    # guard while admitting distant people who actually walk.
                    and (label != "persona" or best["score"] >= .60 or track["moved"])):
                # Piccoli/lontani, e ogni veicolo prima di diventare evento: secondo sguardo ingrandito
                # (una persona di notte scambiata per auto/moto diventa un evento persona).
                if best["box"][3] < SMALL_H or label == "veicolo":
                    seen = yield best
                    if tracks is not runtime["tracks"]:
                        return  # the area changed during the asynchronous confirmation
                    if seen is not None and not in_zone(zone, seen):
                        track.update(hits=0)
                        continue
                    if seen is None or not cfg.get(seen["label"], False):
                        # From close up it is nothing convincing: no event.
                        track.update(hits=0, reject_until=at + 6000)
                        continue
                    if seen["label"] == "veicolo" and (label != "veicolo" or id(best) not in travelling):
                        # A single close-up relabelling cannot prove vehicle movement.
                        continue
                    if seen["label"] != label:
                        # It was something else (a cat, not a person): the event is of that kind.
                        track.update(hits=0, reject_until=at + 6000)
                        other = tracks.get(seen["label"])
                        if not other:
                            other = {"hits": 2, "first": track["first"], "last": at, "event": None,
                                     "origin_box": seen["box"], "moved": True, "motion_seen": True}
                            tracks[seen["label"]] = other
                        other["last"] = at
                        other["last_box"] = seen["box"]
                        if other["event"] is None:
                            other["event"] = self.publish(cid, seen["label"], seen, frame, track["first"])
                        runtime["counts"][label] = max(0, runtime["counts"][label] - 1)
                        changed = True
                        continue
                    if seen["score"] > best["score"]:
                        best = {**best, "score": seen["score"]}
                track["event"] = self.publish(cid, label, best, frame, track["first"])
            elif track["event"] is not None and best["score"] > track["event"]["score"]:
                track["event"]["score"] = round(best["score"], 2)
                track["event"]["box"] = [round(v, 4) for v in best["box"]]
                changed = True
        if changed:
            self.changed()

    def publish(self, cid: str, label: str, det: dict, frame: np.ndarray, at: int) -> dict:
        event_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        event = {"id": event_id, "zones_only": bool(self.config["zones_only"]), "cam": cid, "camName": self.vision.config["cameras"][cid]["name"],
                 "label": label, "score": round(det["score"], 2), "start": at, "end": 0,
                 "box": [round(v, 4) for v in det["box"]]}
        x, y, w, h = det["box"]
        zone = centre.zone(self, self.cam_config(cid)) if self.config["zones_only"] else self.cam_config(cid).get("zone")
        event["in_zone"] = in_zone(zone, det) if zone else None
        image = frame.copy()
        color = {"persona": (0, 196, 255), "veicolo": (245, 169, 63), "animale": (100, 217, 76)}[label]
        cv2.rectangle(image, (int(x * 640), int(y * 360)), (int((x + w) * 640), int((y + h) * 360)), color, 3)
        day_dir = self.event_root / datetime.now().strftime("%Y-%m-%d")
        try:
            day_dir.mkdir(parents=True, exist_ok=True)
            ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
            if ok:
                (day_dir / (event_id + ".jpg")).write_bytes(encoded.tobytes())
        except (OSError, cv2.error) as exc:
            print("EAC Vision AI: immagine evento: " + type(exc).__name__, flush=True)
        try:
            self.queue_alert(event)
        except (sqlite3.Error, OSError) as exc:
            self.last_error = "Coda avvisi: " + type(exc).__name__
            print(self.last_error, flush=True)
            if self.vision.session and self.vision.token:
                asyncio.create_task(self._notify_event(event))
        self.recent.insert(0, event)
        self.recent = self.recent[:500]
        # Persist at detection time as well: a restart during the eight-second
        # tracking window must not erase the event.
        try:
            with (day_dir / "eventi.jsonl").open("a", encoding="utf-8") as out:
                out.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError as exc:
            print("EAC Vision AI: salvataggio evento: " + type(exc).__name__, flush=True)
        self.changed()
        if self.vision.session and self.vision.token:
            self.sensor_sync.set()
            asyncio.create_task(self._send_ha_event(dict(event)))
        return event

    async def notify_targets(self) -> list[str]:
        if not self.vision.session or not self.vision.token:
            raise RuntimeError("Home Assistant non collegato")
        async with self.vision.session.get(core.HA_REST + "/services",
                headers={"Authorization": "Bearer " + self.vision.token}) as response:
            response.raise_for_status()
            services = await response.json()
        return sorted("notify." + name for domain in services if domain.get("domain") == "notify"
                      for name in domain.get("services", {}) if name.startswith("mobile_app_"))

    async def set_notify(self, body: dict) -> dict:
        target = str(body.get("target", ""))
        if target not in await self.notify_targets():
            raise ValueError("Scegli un dispositivo Home Assistant Companion disponibile")
        labels = body.get("labels", [])
        if not isinstance(labels, list) or not labels or any(label not in LABELS for label in labels):
            raise ValueError("Scegli almeno un tipo di evento")
        if not isinstance(body.get("enabled"), bool):
            raise ValueError("Stato notifiche non valido")
        previous = self.config["notify"].get(target, {})
        override = body.get("zone_alerts", previous.get("zone_alerts", False))
        if not isinstance(override, bool):
            raise ValueError("Preferenza Solo zone non valida")
        self.config["notify"][target] = {"enabled": body["enabled"], "labels": list(dict.fromkeys(labels)),
                                         "zone_alerts": override}
        self.save()
        return self.config["notify"][target]

    async def send_notify(self, target: str, title: str, message: str, camera_id: str = "", *, event_id: str = "") -> None:
        if target not in await self.notify_targets():
            raise ValueError("Dispositivo Home Assistant Companion non disponibile")
        assert self.vision.session
        service = target.removeprefix("notify.")
        payload = {"title": title, "message": message}
        if re.fullmatch(r"cam_[0-9a-f]{12}", camera_id):
            link = "eacvision://live?cam=" + camera_id
            payload["data"] = {"url": link, "clickAction": "deep-link://" + link}
        if event_id:
            payload.setdefault("data", {})["tag"] = "eac-" + event_id
        async with self.vision.session.post(core.HA_REST + "/services/notify/" + service,
                json=payload,
                headers={"Authorization": "Bearer " + self.vision.token}) as response:
            response.raise_for_status()
            await response.read()

    def alert_db(self):
        db = sqlite3.connect(self.alert_file, timeout=1)
        if not self.alert_ready:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS alerts(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, eid TEXT UNIQUE NOT NULL,
                    created REAL NOT NULL, body TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS alert_time ON alerts(created);
                CREATE TABLE IF NOT EXISTS deliveries(
                    seq INTEGER, target TEXT, due REAL, tries INTEGER DEFAULT 0,
                    PRIMARY KEY(seq,target));
                CREATE INDEX IF NOT EXISTS retry_time ON deliveries(due);
            """)
            self.alert_ready = True
        return db

    @staticmethod
    def zone_event(event):
        # Before 0.2.49 armed events were already filtered at detection.
        return bool(event.get("zones_only") and event.get("label") == "persona"
                    and event.get("in_zone") is not False)

    @staticmethod
    def wants_alert(choice, event):
        armed = event.get("zones_only", False)
        if armed and not VisionAI.zone_event(event):
            return False
        return ((choice.get("enabled") and event["label"] in choice.get("labels", []))
                or (armed and choice.get("zone_alerts", False)))

    def queue_alert(self, event):
        if event.get("zones_only") and not self.zone_event(event):
            return
        # Commit the cursor and all destinations together before any HTTP request.
        now = time.time()
        with closing(self.alert_db()) as db, db:
            if now >= self.alert_gc:
                db.execute("DELETE FROM deliveries WHERE seq IN (SELECT seq FROM alerts WHERE created<?)", (now-86400,))
                db.execute("DELETE FROM alerts WHERE created<?", (now-86400,))
                self.alert_gc = now + 600
            # Keep JS-safe increasing IDs even after a fresh database is created.
            row = db.execute("""INSERT OR IGNORE INTO alerts(seq,eid,created,body)
                VALUES(MAX(?,COALESCE((SELECT MAX(seq) FROM alerts),0)+1),?,?,?)""",
                (int(now * 1000000), event["id"], now, json.dumps(event)))
            if not row.rowcount:
                return
            event["seq"] = row.lastrowid
            for target, choice in self.config["notify"].items():
                if self.wants_alert(choice, event):
                    db.execute("INSERT INTO deliveries(seq,target,due) VALUES(?,?,?)",
                               (row.lastrowid, target, now))
        self.alert_wake.set()

    def alert_page(self, after, limit, target=""):
        with closing(self.alert_db()) as db:
            # Bootstrap includes the last minute. Reconnects resume the saved cursor.
            if after > db.execute("SELECT IFNULL(MAX(seq),0) FROM alerts").fetchone()[0]:
                after = 0
            since = time.time() - (86400 if after else 60)
            rows = db.execute("SELECT seq,body FROM alerts WHERE seq>? AND created>=? ORDER BY seq LIMIT ?",
                              (after, since, max(1, min(500, limit))))
            page = [dict(json.loads(body), seq=seq) for seq, body in rows]
            if target and page:
                assigned = {r[0] for r in db.execute(
                    "SELECT seq FROM deliveries WHERE seq BETWEEN ? AND ? AND target=?",
                    (page[0]["seq"], page[-1]["seq"], target))}
                for item in page:
                    item["companion"] = item["seq"] in assigned
            return page

    async def deliver(self, target, event):
        if not self.wants_alert(self.config["notify"].get(target, {}), event):
            return
        label = event["label"]
        armed = event.get("zones_only", False)
        eid = event.get("id", "")
        marker = (target, eid or event.get("cam", ""), label)
        # Legacy events without an ID retain their normal cooldown.
        now = time.monotonic()
        if len(self.last_notify) > 1024:
            self.last_notify = {k: v for k, v in self.last_notify.items() if now - v < 60}
        if (eid or not armed) and now - self.last_notify.get(marker, -1e9) < 60:
            return
        self.last_notify[marker] = now
        try:
            stamp = datetime.fromtimestamp(event["start"] / 1000).strftime("%H:%M:%S")
            title = "Possibile intrusione" if armed else label.capitalize()
            message = (f"Attenzione, possibile intrusione in {event['camName']} alle {stamp}. Controllare urgentemente."
                       if armed else event["camName"] + " · rilevato alle " + stamp)
            await asyncio.wait_for(self.send_notify(target, "EAC Vision · " + title, message,
                                                    event["cam"], event_id=eid), 12)
        except BaseException:
            self.last_notify.pop(marker, None)
            raise

    async def _notify_event(self, event):
        for target in list(self.config["notify"]):
            try:
                await self.deliver(target, event)
            except Exception as exc:
                print("EAC Vision AI: notifica non inviata: " + type(exc).__name__, flush=True)

    async def dispatch_one(self, seq, target, tries, created, body):
        due = None
        try:
            if time.time() - created < 900:
                await self.deliver(target, json.loads(body))
            else:
                self.last_error = "Notifica scaduta: " + str(seq)
                print(self.last_error, flush=True)
        except Exception as exc:
            due = time.time() + (2, 5, 15, 30, 60)[min(tries, 4)]
            self.last_error = "Nuovo tentativo Companion: " + type(exc).__name__
            print(self.last_error, flush=True)
        with closing(self.alert_db()) as db, db:
            db.execute("UPDATE deliveries SET due=?, tries=tries+1 WHERE seq=? AND target=?",
                       (due, seq, target))

    async def dispatch_alerts(self):
        # One consumer. No connection or transaction held across network waits.
        while True:
            self.alert_wake.clear()
            with closing(self.alert_db()) as db:
                rows = db.execute("""SELECT seq,target,tries,created,body FROM deliveries
                    JOIN alerts USING(seq) WHERE due<=? ORDER BY due,seq LIMIT 8""", (time.time(),)).fetchall()
            if rows:
                results = await asyncio.gather(*(self.dispatch_one(*r) for r in rows), return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        raise result
                continue
            try:
                await asyncio.wait_for(self.alert_wake.wait(), 2)
            except asyncio.TimeoutError:
                pass


    async def _send_ha_event(self, event: dict):
        zone = self.cam_config(event["cam"]).get("zone")
        active = event.get("zones_only", self.config["zones_only"])
        inside = event["in_zone"] if "in_zone" in event else (in_zone(zone, event) if zone else None)
        if active and (inside is False or event["label"] != "persona"):
            return
        data = {"camera_id": event["cam"], "camera_name": event["camName"],
                "label": event["label"], "score": event["score"], "start": event["start"],
                "event_id": event["id"], "zones_only": active, "in_zone": inside}
        try:
            async with self.vision.session.post(core.HA_REST + "/events/eac_vision_ai", json=data,
                    headers={"Authorization": "Bearer " + self.vision.token}) as response:
                response.raise_for_status()
                await response.read()
        except Exception as exc:
            print("EAC Vision AI: invio evento HA", type(exc).__name__, flush=True)

    def sensor_states(self, stopping=False):
        now = int(time.time() * 1000)
        for cid, cam in self.vision.configured():
            cfg = self.cam_config(cid)
            rt = self.runtime.get(cid, {})
            available = (not stopping and self.config["enabled"] and cfg["detect"]
                         and rt.get("watching") and now - rt.get("last_infer", 0) < 30000)
            active = set()
            zone = centre.zone(self, cfg)
            if available and centre.allowed(self, cid):
                for label, track in rt.get("tracks", {}).items():
                    event = track.get("event")
                    if (event and not event["end"] and cfg.get(label) and now - track["last"] <= 8000
                            and (not self.config["zones_only"] or label == "persona")
                            and in_zone(zone, event)):
                        active.add(label)
            name = re.sub(r"\s+(?:CS-\S+\s+)?mainStream$", "", cam["name"], flags=re.I)
            for label in ("rilevamento", *LABELS):
                entity = "binary_sensor.eac_vision_" + cid + "_" + label
                on = bool(active) if label == "rilevamento" else label in active
                state = ("on" if on else "off") if available else "unavailable"
                yield entity, {"state": state, "attributes": {
                    "friendly_name": "EAC Vision · " + name + " · " + label.capitalize(),
                    "device_class": "motion", "camera_id": cid, "tipo": label}}

    async def write_sensors(self, stopping=False):
        states = dict(self.sensor_states(stopping))
        for entity in self.sensor_sent.keys() - states.keys():
            states[entity] = dict(self.sensor_sent[entity], state="unavailable")
        gate = asyncio.Semaphore(4)
        async def send(entity, payload):
            async with gate:
                try:
                    async with self.vision.session.post(core.HA_REST + "/states/" + entity,
                            headers={"Authorization": "Bearer " + self.vision.token},
                            json=payload, timeout=aiohttp.ClientTimeout(total=4)) as response:
                        response.raise_for_status()
                        await response.read()
                    self.sensor_sent[entity] = payload
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    self.sensor_sent.pop(entity, None)
        await asyncio.gather(*(send(k, v) for k, v in states.items() if self.sensor_sent.get(k) != v))

    async def sync_sensors(self):
        check = time.monotonic() + 60
        while True:
            self.sensor_sync.clear()
            if time.monotonic() >= check:
                # Restore virtual sensors if HA restarted separately.
                for key in list(self.sensor_sent):
                    if key not in self.vision.states:
                        self.sensor_sent.pop(key)
                check = time.monotonic() + 60
            await self.write_sensors()
            try:
                await asyncio.wait_for(self.sensor_sync.wait(), 1)
            except asyncio.TimeoutError:
                pass

    def close_event(self, track):
        event = track["event"]
        event["end"] = track["last"]
        path = self.event_root / datetime.fromtimestamp(event["start"] / 1000).strftime("%Y-%m-%d") / "eventi.jsonl"
        try:
            with path.open("a", encoding="utf-8") as out:
                out.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError as exc:
            print("EAC Vision AI: chiusura evento: " + type(exc).__name__, flush=True)

    def expire(self):
        now = int(time.time() * 1000)
        for runtime in self.runtime.values():
            for label, track in list(runtime["tracks"].items()):
                if track["event"] and now - track["last"] > 8000:
                    self.close_event(track)
                    runtime["tracks"].pop(label)
                    self.changed()
                elif not track["event"] and now - track["last"] > 6000 and now > track.get("reject_until", 0):
                    runtime["tracks"].pop(label)
            if now - runtime["last_infer"] > 4000 and any(runtime["counts"].values()):
                runtime["counts"] = dict.fromkeys(LABELS, 0)
                self.changed()

    def _load_recent(self):
        paths = sorted(self.event_root.glob("*/eventi.jsonl"), reverse=True)[:7]
        signature = []
        for path in paths:
            try:
                stat = path.stat()
                signature.append((path.name, path.parent.name, stat.st_mtime_ns, stat.st_size))
            except OSError:
                continue
        signature = tuple(signature)
        if signature == self.recent_sig and self.recent_sig:
            return  # nothing new in the journal: no need to read it again
        self.recent_sig = signature
        found = {}
        for path in paths:
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        event = json.loads(line)
                        if isinstance(event, dict) and EVENT_ID.fullmatch(event.get("id", "")):
                            found[event["id"]] = event
                    except (ValueError, TypeError):
                        continue
            except OSError:
                continue
        ordered = sorted(found.values(), key=lambda item: item["start"], reverse=True)
        self.recent = ordered[:500]
        self.zone_recent = [e for e in ordered if self.zone_event(e)][:500]

    async def cleanup(self):
        while True:
            cutoff = datetime.now().date() - timedelta(days=max(7, int(self.vision.config["retention_days"])))
            for path in self.event_root.iterdir() if self.event_root.exists() else []:
                try:
                    if path.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.name) and datetime.strptime(path.name, "%Y-%m-%d").date() < cutoff:
                        shutil.rmtree(path)
                except (OSError, ValueError):
                    continue
            await asyncio.sleep(3600)

    def events(self, cam: str = "", label: str = "", before: int = 0, limit: int = 60, zones=False) -> list[dict]:
        # A low-priority archive recovery job can add past events while the NVR
        # keeps running. Read the small event journal again so they appear in
        # the Events view without restarting the live camera workers.
        self._load_recent()
        return [event for event in (self.zone_recent if zones else self.recent) if (not cam or event["cam"] == cam)
                and (not label or event["label"] == label) and (not before or event["start"] < before)][:max(1, min(limit, 500))]

    def day_events(self, day: str, cam: str = "", label: str = "") -> list[dict]:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                raise ValueError
            date = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError("Data eventi non valida") from exc
        start = int(datetime.combine(date, datetime.min.time()).timestamp() * 1000)
        end = int(datetime.combine(date + timedelta(days=1), datetime.min.time()).timestamp() * 1000)
        found = {event["id"]: event for event in self.recent if start <= event["start"] < end}
        path = self.event_root / day / "eventi.jsonl"
        try:
            with path.open(encoding="utf-8") as source:
                for line in source:
                    try:
                        event = json.loads(line)
                        if EVENT_ID.fullmatch(event.get("id", "")) and start <= event["start"] < end:
                            found[event["id"]] = event
                    except (ValueError, KeyError, TypeError):
                        continue
        except FileNotFoundError:
            pass
        return sorted((event for event in found.values() if (not cam or event["cam"] == cam)
                       and (not label or event["label"] == label)), key=lambda event: event["start"])

    def image(self, event_id: str) -> Path | None:
        if not EVENT_ID.fullmatch(event_id):
            return None
        day = f"{event_id[:4]}-{event_id[4:6]}-{event_id[6:8]}"
        path = self.event_root / day / (event_id + ".jpg")
        return path if path.is_file() and not path.is_symlink() else None

    def state(self) -> dict:
        cams = {}
        online = self.online()
        enabled_cams = [cid for cid, _ in self.vision.configured()
                        if self.cam_config(cid)["detect"] and online.get(cid) is not False]
        admitted = set(enabled_cams[:int(self.config["max_cameras"])])
        now = int(time.time() * 1000)
        for cid, cam in self.vision.configured():
            cfg = self.cam_config(cid)
            runtime = self.runtime.get(cid, {})
            cams[cid] = {"name": cam["name"], "detect": cfg["detect"], "sensitivity": cfg["sensitivity"],
                         "idle_interval_ms": cfg["idle_interval_ms"], "online": online.get(cid),
                         "zone": zone_bounds(cfg.get("zone")), "zone_points": zone_points(cfg.get("zone")),
                         "labels": {label: cfg[label] for label in LABELS}, "watching": runtime.get("watching", False),
                         "error": runtime.get("error", ""), "motion": runtime.get("motion", False),
                         "source": "Profilo ONVIF leggero" if cid in self.low_streams else "Profilo principale",
                         "decode": runtime.get("decode", ""),
                         "frames": runtime.get("frames", 0), "inferences": runtime.get("inferences", 0),
                         "focus_looks": runtime.get("focus_looks", 0),
                         "last_frame": runtime.get("last_frame", 0), "last_infer": runtime.get("last_infer", 0),
                         "limited": cfg["detect"] and cid not in admitted,
                         "frame_age_s": round((now - runtime["last_frame"]) / 1000, 1) if runtime.get("last_frame") else None,
                         **{label: runtime.get("counts", {}).get(label, 0) for label in LABELS},
                         "active": [t["event"]["id"] for t in runtime.get("tracks", {}).values() if t["event"]],
                         "last": next((e for e in self.recent if e["cam"] == cid), None)}
        return {"zones_only": self.config["zones_only"], "zone_helper": ZONE_HELPER if self.zone_linked else None,
                "health": dict(samples=self.samples, gaps=self.gaps, minutes=int((time.monotonic()-self.observed_since)/60), fps=self.fps, restarts=self.restarts, pending=len(self.pending), last_error=self.last_error), "rev": self.rev, "enabled": self.config["enabled"], "available": self.detector is not None,
                "status": self.status_text, "device": self.detector.device if self.detector else "",
                "ms": round(self.avg_ms, 1), "inferences": self.inferences, "second_looks": self.second_looks,
                "max_cameras": self.config["max_cameras"], "latency": int(self.vision.config.get("latency", 0) or 0),
                "latency_needed": self.vision.manual_latency_in_use(),
                "cams": cams}

    async def wait_state(self, rev: int, seconds: int) -> dict:
        if rev == self.rev and seconds:
            event = self.change
            try:
                await asyncio.wait_for(event.wait(), min(25, max(0, seconds)))
            except asyncio.TimeoutError:
                pass
        return self.state()

    def reset_zone_tracks(self, cid):
        self.sensor_sync.set()
        runtime = self.runtime.get(cid)
        if runtime:
            for track in runtime["tracks"].values():
                if track["event"]:
                    self.close_event(track)
            runtime.update(tracks={}, static={}, counts=dict.fromkeys(LABELS, 0),
                           zone_revision=runtime.get("zone_revision", 0) + 1)
        self.pending.pop(cid, None)
        self.queued.pop(cid, None)
        self.focus.pop(cid, None)

    def set_zones(self, active, from_ha=False, profile=None):
        if not isinstance(active, bool):
            raise ValueError("Stato zone non valido")
        previous = self.config["zones_only"]
        old = self.config.get("profile", "night")
        new = (profile or "night") if active else "night"
        if active != previous or (profile and old != new):
            self.config["profile"] = new
            self.config["zones_only"] = active
            try:
                self.save()
            except Exception:
                self.config["profile"] = old
                self.config["zones_only"] = previous
                raise
            for cid in set(self.config["cams"]) | set(self.runtime):
                self.reset_zone_tracks(cid)
            self.changed()
        if not from_ha:
            self.zone_pending = True
            self.zone_sync.set()

    def set(self, body: dict) -> dict:
        if "zone_enabled" in body:
            raise ValueError("Aggiorna l’app e usa il comando generale Solo zone AI")
        if "zones_only" in body:
            if len(body) != 1:
                raise ValueError("Il comando Solo zone AI vale per tutte le telecamere")
            self.set_zones(body["zones_only"])
            return self.state()
        if "zone" in body:
            cid = body.get("cam")
            if cid not in self.vision.config["cameras"] or set(body) != {"cam", "zone"}:
                raise ValueError("Seleziona una telecamera per la zona")
            cfg = self.cam_config(cid)
            zone = validate_zone(body["zone"])
            self.config["cams"][cid] = dict(cfg, zone=zone)
            try:
                self.save()
            except Exception:
                self.config["cams"][cid] = cfg
                raise
            if self.config["zones_only"] and zone != cfg.get("zone"):
                self.reset_zone_tracks(cid)
            self.changed()
            return self.state()
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise ValueError("Stato AI non valido")
            self.config["enabled"] = body["enabled"]
        if "max_cameras" in body:
            value = int(body["max_cameras"])
            if not 1 <= value <= 16:
                raise ValueError("Scegli da 1 a 16 camere AI")
            self.config["max_cameras"] = value
        if "latency" in body:
            value = int(body["latency"])
            if not 0 <= value <= 30:
                raise ValueError("Latenza tra 0 e 30 secondi")
            self.vision.config["latency"] = value
            self.vision.save()
        cid = body.get("cam")
        if cid:
            if cid not in self.vision.config["cameras"]:
                raise ValueError("Telecamera non trovata")
            cfg = self.cam_config(cid)
            for name in ("detect", *LABELS):
                if name in body:
                    if not isinstance(body[name], bool):
                        raise ValueError("Impostazione AI non valida")
                    cfg[name] = body[name]
            if "sensitivity" in body:
                value = int(body["sensitivity"])
                if value not in (0, 1, 2):
                    raise ValueError("Sensibilità non valida")
                cfg["sensitivity"] = value
            if "idle_interval_ms" in body:
                value = int(body["idle_interval_ms"])
                if value not in (1500, 2500, 4000):
                    raise ValueError("Frequenza di controllo non valida")
                cfg["idle_interval_ms"] = value
        self.save()
        self.changed()
        return self.state()
