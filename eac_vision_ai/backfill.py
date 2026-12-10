"""Recover AI events from a day of completed H24 recordings.

Run inside the AI add-on with ``nice -n 19 python3 /opt/eac/backfill.py --day YYYY-MM-DD``.
It uses one FFmpeg decoder and one ONNX inference session, resumes by filename,
and never sends historical phone or Home Assistant notifications.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

import core
from ai import (Detector, LABELS, MODEL, SMALL_H, box_moved, hw_decode_args, iou, motion_mask,
                relevant_motion, small_gray)

WIDTH, HEIGHT, FPS = 640, 360, 2
FRAME_BYTES = WIDTH * HEIGHT * 3


def atomic_json(path: Path, value: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def load_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def existing_events(day_dir: Path) -> list[dict]:
    found = {}
    try:
        with (day_dir / "eventi.jsonl").open(encoding="utf-8") as source:
            for line in source:
                try:
                    event = json.loads(line)
                    if isinstance(event, dict) and event.get("id"):
                        found[event["id"]] = event
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return list(found.values())


def overlaps_saved(saved: list[dict], cid: str, label: str, start: int, end: int) -> bool:
    for event in saved:
        if event.get("cam") != cid or event.get("label") != label:
            continue
        old_start = int(event.get("start", 0))
        old_end = int(event.get("end", 0)) or old_start
        if old_start <= end + 8000 and old_end >= start - 8000:
            return True
    return False


class CameraScan:
    def __init__(self, cid: str, name: str, cfg: dict, detector: Detector,
                 day: str, day_dir: Path, saved: list[dict], force_every_ms: int = 0):
        self.cid, self.name, self.cfg, self.detector = cid, name, cfg, detector
        self.day, self.day_dir, self.saved = day, day_dir, saved
        self.background = None
        self.motion_until = 0
        self.tracks: dict[str, dict] = {}
        self.new_events = 0
        self.frames = 0
        self.inferences = 0
        self.force_every_ms = force_every_ms
        self.last_forced = 0

    def finish_track(self, label: str) -> None:
        track = self.tracks.pop(label, None)
        if not track or track["hits"] < 2 or (label == "persona" and not track["qualified"]):
            return
        first, last = track["first"], track["last"]
        if datetime.fromtimestamp(first / 1000).strftime("%Y-%m-%d") != self.day:
            return
        verify = getattr(self.detector, "verify", None)
        if verify and track["box"][3] < SMALL_H:
            # Same second look as the live AI: small, distant objects are checked zoomed in.
            seen = verify(track["frame"], {"label": label, "score": track["score"], "box": track["box"]})
            if seen is None or not self.cfg.get(seen["label"], True):
                return
            if seen["label"] != label:
                label, track["score"], track["box"] = seen["label"], seen["score"], seen["box"]
            else:
                track["score"] = max(track["score"], seen["score"])
        if overlaps_saved(self.saved, self.cid, label, first, last):
            return
        event_id = datetime.fromtimestamp(first / 1000).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        box = track["box"]
        event = {"id": event_id, "cam": self.cid, "camName": self.name,
                 "label": label, "score": round(track["score"], 2),
                 "start": first, "end": last,
                 "box": [round(v, 4) for v in box]}
        image = track["frame"].copy()
        x, y, w, h = box
        color = {"persona": (0, 196, 255), "veicolo": (245, 169, 63), "animale": (100, 217, 76)}[label]
        cv2.rectangle(image, (int(x * WIDTH), int(y * HEIGHT)),
                      (int((x + w) * WIDTH), int((y + h) * HEIGHT)), color, 3)
        ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 82])
        if ok:
            (self.day_dir / (event_id + ".jpg")).write_bytes(encoded.tobytes())
        line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(self.day_dir / "eventi.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        self.saved.append(event)
        self.new_events += 1

    def expire(self, at: int) -> None:
        for label, track in list(self.tracks.items()):
            if at - track["last"] > 8000:
                self.finish_track(label)

    def observe(self, frame: np.ndarray, at: int) -> None:
        self.frames += 1
        self.expire(at)
        gray = small_gray(frame)
        if self.background is None:
            self.background = gray.astype(np.float32)
            return
        mask = motion_mask(gray, self.background)
        cv2.accumulateWeighted(gray, self.background, .08)
        sensitivity = max(0, min(2, int(self.cfg.get("sensitivity", 1))))
        fraction = np.count_nonzero(mask) / mask.size
        if (.008, .003, .001)[sensitivity] < fraction < .85:
            self.motion_until = at + 3000
        forced = at >= self.motion_until
        if forced:
            if not self.force_every_ms or at - self.last_forced < self.force_every_ms:
                return
            self.last_forced = at
        self.inferences += 1
        detections = self.detector.infer(frame)
        shift = (-.1, 0, .1)[sensitivity]
        for label in LABELS:
            if not self.cfg.get(label, True):
                continue
            minimum = (.46 if label == "animale" else .50) - shift
            matches = [d for d in detections if d["label"] == label and d["score"] >= minimum
                       and relevant_motion(label, d, mask)]
            if not matches:
                continue
            best = max(matches, key=lambda d: d["score"])
            track = self.tracks.get(label)
            if track and (at - track["last"] > 4000 or
                          (track["hits"] < 2 and iou(track["box"], best["box"]) < .1)):
                self.finish_track(label)
                track = None
            if not track:
                track = {"first": at, "last": at, "hits": 0, "score": 0.0,
                         "box": best["box"], "origin_box": best["box"],
                         "qualified": False, "frame": frame.copy()}
                self.tracks[label] = track
            track["last"] = at
            track["hits"] += 1
            if label == "persona" and (best["score"] >= .60 or box_moved(track["origin_box"], best["box"])):
                track["qualified"] = True
            if best["score"] > track["score"]:
                track["score"] = best["score"]
                track["box"] = best["box"]
                track["frame"] = frame.copy()

    def finish(self) -> None:
        for label in list(self.tracks):
            self.finish_track(label)


def scan_clip(path: Path, scan: CameraScan, latency_ms: int, fps: int = FPS, hw: bool = True) -> None:
    start = int(datetime.strptime(path.stem, "%Y-%m-%d_%H-%M-%S").timestamp() * 1000) - latency_ms
    args = [core.FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
            *hw_decode_args(hw), "-i", str(path), "-map", "0:v:0", "-an", "-sn", "-vf",
            f"fps={fps},scale=640:360:force_original_aspect_ratio=decrease:flags=bilinear,"
            "pad=640:360:(ow-iw)/2:(oh-ih)/2", "-pix_fmt", "bgr24", "-threads:v", "1",
            "-f", "rawvideo", "pipe:1"]
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    assert process.stdout
    index = 0
    try:
        while True:
            raw = process.stdout.read(FRAME_BYTES)
            if len(raw) != FRAME_BYTES:
                break
            frame = np.frombuffer(raw, np.uint8).reshape(HEIGHT, WIDTH, 3)
            scan.observe(frame, start + index * 1000 // fps)
            index += 1
        process.wait(timeout=10)
        if process.returncode:
            raise RuntimeError("FFmpeg video decode failed")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True, help="Local calendar date YYYY-MM-DD")
    parser.add_argument("--max-clips", type=int, default=0, help="Pilot limit; 0 means the whole day")
    parser.add_argument("--pause-seconds", type=float, default=2.0,
                        help="Idle time after each clip, to leave CPU headroom for live recording")
    parser.add_argument("--from-hour", type=int, default=0, help="Start hour (inclusive) for a focused scan")
    parser.add_argument("--to-hour", type=int, default=24, help="End hour (exclusive) for a focused scan")
    parser.add_argument("--fps", type=int, default=FPS, help="Frames per second, 2 to 5")
    parser.add_argument("--force-every-ms", type=int, default=0,
                        help="Also analyze a still frame every N milliseconds, even without motion")
    parser.add_argument("--rescan", action="store_true", help="Use a separate checkpoint for the focused scan")
    parser.add_argument("--camera", help="Scan only this configured camera ID")
    args = parser.parse_args()
    datetime.strptime(args.day, "%Y-%m-%d")
    if not (0 <= args.from_hour < args.to_hour <= 24 and 2 <= args.fps <= 5
            and (args.force_every_ms == 0 or 1000 <= args.force_every_ms <= 30000)):
        parser.error("Invalid scan hours, frame rate or forced analysis interval")
    cv2.setNumThreads(1)
    vision = core.Vision()
    if args.camera and args.camera not in vision.config["cameras"]:
        parser.error("Camera not configured")
    root = vision.storage_root(require_space=False)
    if not root:
        raise SystemExit("Recording disk/NAS not mounted")
    ai_cfg = load_json(core.DATA / "ai.json")
    detector = Detector(MODEL)
    day_dir = core.DATA / "ai_events" / args.day
    day_dir.mkdir(parents=True, exist_ok=True)
    tag = (f"camera_{args.camera}_" if args.camera else "")
    tag += (f"detail_{args.from_hour:02d}-{args.to_hour:02d}_" if args.rescan else "")
    progress_path = core.DATA / ("ai_backfill_" + tag + args.day + ".json")
    progress = load_json(progress_path)
    progress.setdefault("day", args.day)
    progress.setdefault("cameras", {})
    progress.setdefault("started_at", int(time.time()))
    progress["finished"] = False
    progress["updated_at"] = int(time.time())
    atomic_json(progress_path, progress)
    saved = existing_events(day_dir)
    processed = 0
    # A standalone archive job does not connect to Home Assistant/go2rtc, so
    # Vision.sources is intentionally empty; use the persisted camera list.
    for cid, cam in vision.config["cameras"].items():
        if args.camera and cid != args.camera:
            continue
        cfg = ai_cfg.get("cams", {}).get(cid, {})
        if not cfg.get("detect", True):
            continue
        files = vision.completed_recording_files(cid, args.day)
        files = [path for path in files if args.from_hour <= int(path.name[11:13]) < args.to_hour]
        cursor = progress["cameras"].get(cid, {}).get("last_file", "")
        files = [path for path in files if path.name > cursor]
        scan = CameraScan(cid, cam["name"], cfg, detector, args.day, day_dir, saved,
                          force_every_ms=args.force_every_ms)
        print(f"Camera {cam['name']}: {len(files)} completed clips to scan", flush=True)
        for index, path in enumerate(files, 1):
            try:
                # lo stesso orario che le app mostrano per quel file (core.Vision.segments)
                clip_start = datetime.strptime(path.stem, "%Y-%m-%d_%H-%M-%S").timestamp()
                latency_ms = vision.recorded_latency(cid, clip_start) * 1000
                try:
                    scan_clip(path, scan, latency_ms, args.fps)
                except RuntimeError:
                    if not hw_decode_args():
                        raise
                    # GPU decode refused this clip: same clip again on CPU.
                    scan_clip(path, scan, latency_ms, args.fps, hw=False)
            except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, cv2.error) as exc:
                print(f"Skipped unreadable clip {path.name}: {type(exc).__name__}", flush=True)
                progress["decode_errors"] = int(progress.get("decode_errors", 0)) + 1
            processed += 1
            progress["cameras"][cid] = {"name": cam["name"], "last_file": path.name,
                                         "clips": index, "frames": scan.frames,
                                         "inferences": scan.inferences, "new_events": scan.new_events}
            if index % 10 == 0:
                # Persist tracks before advancing the durable cursor. A crash
                # may repeat up to nine clips, but journal dedup handles that.
                scan.finish()
                progress["updated_at"] = int(time.time())
                atomic_json(progress_path, progress)
            if index % 100 == 0:
                print(f"{cam['name']}: {index}/{len(files)} clips, {scan.new_events} recovered events", flush=True)
            if args.max_clips and processed >= args.max_clips:
                scan.finish()
                progress["updated_at"] = int(time.time())
                atomic_json(progress_path, progress)
                print("Pilot limit reached; resume by running without --max-clips", flush=True)
                return
            time.sleep(max(0.0, min(30.0, args.pause_seconds)))
        scan.finish()
        progress["updated_at"] = int(time.time())
        atomic_json(progress_path, progress)
    progress["finished"] = True
    progress["updated_at"] = int(time.time())
    atomic_json(progress_path, progress)
    print("Archive recovery finished", flush=True)


if __name__ == "__main__":
    main()
