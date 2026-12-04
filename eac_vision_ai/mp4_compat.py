"""Serve Apple-compatible HEVC MP4 files without decoding the video."""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path


def _boxes(data: bytes, start: int = 0, end: int | None = None):
    end = len(data) if end is None else min(end, len(data))
    while start + 8 <= end:
        size = int.from_bytes(data[start:start + 4], "big")
        kind = data[start + 4:start + 8]
        header = 8
        if size == 1:
            if start + 16 > end:
                break
            size = int.from_bytes(data[start + 8:start + 16], "big")
            header = 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            break
        yield kind, start + header, start + size
        start += size


def _moov(path: Path) -> bytes | None:
    try:
        with path.open("rb") as source:
            size = source.seek(0, os.SEEK_END)
            offset = 0
            while offset + 8 <= size:
                source.seek(offset)
                header = source.read(16)
                length = int.from_bytes(header[:4], "big")
                header_size = 16 if length == 1 else 8
                if length == 1:
                    length = int.from_bytes(header[8:16], "big")
                elif length == 0:
                    length = size - offset
                if length < header_size or offset + length > size:
                    return None
                if header[4:8] == b"moov":
                    if length > 4 * 1024 * 1024:
                        return None
                    source.seek(offset + header_size)
                    return source.read(length - header_size)
                offset += length
    except OSError:
        pass
    return None


def _audio_tracks(moov: bytes):
    for kind, a, b in _boxes(moov):
        if kind != b"trak":
            continue
        children = list(_boxes(moov, a, b))
        for media_kind, ma, mb in children:
            if media_kind != b"mdia":
                continue
            media = list(_boxes(moov, ma, mb))
            if any(k == b"hdlr" and moov[x + 8:x + 12] == b"soun"
                   for k, x, y in media if x + 12 <= y):
                yield children, media


def recorded_audio_samples(path: Path) -> bool | None:
    """True only when an MP4 audio track contains samples, not just an empty header."""
    moov = _moov(path)
    if moov is None:
        return None
    for _, media in _audio_tracks(moov):
        for k, x, y in media:
            if k != b"minf":
                continue
            for sk, sx, sy in _boxes(moov, x, y):
                if sk != b"stbl":
                    continue
                for tk, tx, ty in _boxes(moov, sx, sy):
                    if tk in (b"stsz", b"stz2") and tx + 12 <= ty:
                        if int.from_bytes(moov[tx + 8:tx + 12], "big") > 0:
                            return True
    return False


def needs_audio_edit_fix(path: Path) -> bool:
    """Old segmented MP4s may point the audio edit list far beyond a 30-second clip."""
    moov = _moov(path)
    if moov is None:
        return False
    for children, _ in _audio_tracks(moov):
        for kind, a, b in children:
            if kind != b"edts":
                continue
            for ek, x, y in _boxes(moov, a, b):
                if ek != b"elst" or x + 8 > y:
                    continue
                version = moov[x]
                count = min(int.from_bytes(moov[x + 4:x + 8], "big"), 16)
                offset = x + 8
                width = 8 if version == 1 else 4
                for _ in range(count):
                    if offset + width * 2 + 4 > y:
                        break
                    duration = int.from_bytes(moov[offset:offset + width], "big")
                    media_time = int.from_bytes(moov[offset + width:offset + width * 2], "big", signed=True)
                    if duration > 86_400_000 or media_time > 10_000_000:
                        return True
                    offset += width * 2 + 4
    return False


def needs_hvc1(path: Path) -> bool:
    """The HEVC sample entry is in moov, regardless of its position in the file."""
    moov = _moov(path)
    return moov is not None and b"hev1" in moov and b"hvcC" in moov


class Mp4Compatibility:
    def __init__(self, data: Path, ffmpeg: str, max_bytes: int = 256 * 1024 * 1024):
        self.directory = data / "apple_mp4"
        self.ffmpeg = ffmpeg
        self.max_bytes = max_bytes
        self.lock = asyncio.Lock()

    async def compatible_path(self, source: Path) -> Path:
        """Repair broken audio timelines and HEVC tags without decoding the video."""
        try:
            stat = await asyncio.to_thread(source.stat)
            identity = f"v2:{source}:{stat.st_size}:{stat.st_mtime_ns}".encode()
            target = self.directory / (hashlib.sha256(identity).hexdigest() + ".mp4")
            if target.is_file():
                return target
            apple_tag = await asyncio.to_thread(needs_hvc1, source)
            bad_audio_edit = await asyncio.to_thread(needs_audio_edit_fix, source)
            if not apple_tag and not bad_audio_edit:
                return source
            async with self.lock:
                if target.is_file():
                    return target
                self.directory.mkdir(parents=True, exist_ok=True)
                temporary = target.with_suffix(".partial")
                try:
                    process = await asyncio.create_subprocess_exec(
                        self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
                        "-ignore_editlist", "1", "-i", str(source), "-map", "0:v:0", "-map", "0:a?",
                        "-c", "copy", *(["-tag:v:0", "hvc1"] if apple_tag else []),
                        "-use_editlist", "0", "-movflags", "+faststart",
                        "-f", "mp4", "-y", str(temporary),
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                    try:
                        _, error = await asyncio.wait_for(process.communicate(), timeout=60)
                    except asyncio.TimeoutError:
                        process.kill()
                        await process.communicate()
                        raise RuntimeError("Remux HEVC scaduto")
                    if process.returncode or not temporary.is_file() or temporary.stat().st_size == 0:
                        raise RuntimeError("Remux HEVC fallito: " + error[-300:].decode("utf-8", "replace"))
                    temporary.replace(target)
                    try:
                        await asyncio.to_thread(self._trim, target)
                    except OSError:
                        pass  # A cache cleanup failure must not hide a playable file.
                    return target
                finally:
                    temporary.unlink(missing_ok=True)
        except (OSError, RuntimeError) as exc:
            print("EAC Vision: compatibilità MP4 Apple: " + type(exc).__name__, flush=True)
            return source

    def _trim(self, keep: Path) -> None:
        files = sorted(((p.stat().st_mtime_ns, p.stat().st_size, p)
                        for p in self.directory.glob("*.mp4") if p.is_file() and not p.is_symlink()))
        total = sum(size for _, size, _ in files)
        for _, size, path in files:
            if total <= self.max_bytes:
                break
            if path == keep:
                continue
            path.unlink(missing_ok=True)
            total -= size


class Mp4Conversion:
    """Conversione H.264 a richiesta di una registrazione, per i dispositivi che
    non decodificano il codec della telecamera (di solito H.265). Cache su disco."""

    def __init__(self, data: Path, ffmpeg: str, max_bytes: int = 300 * 1024 * 1024):
        self.directory = data / "converted_mp4"
        self.ffmpeg = ffmpeg
        self.max_bytes = max_bytes
        self.lock = asyncio.Lock()

    async def converted_path(self, source: Path, height: int) -> Path | None:
        """Copia H.264 in cache all'altezza richiesta; None = si lascia l'originale."""
        try:
            if height not in (180, 360, 480, 720) or source.stat().st_size > self.max_bytes:
                return None
            identity = f"v2:{source}:{source.stat().st_size}:{source.stat().st_mtime_ns}:{height}".encode()
            target = self.directory / (hashlib.sha256(identity).hexdigest() + ".mp4")
            if target.is_file():
                return target
            async with self.lock:
                if target.is_file():
                    return target
                self.directory.mkdir(parents=True, exist_ok=True)
                temporary = target.with_suffix(".partial")
                try:
                    error = ""
                    for video_args in (
                        ["-vf", f"scale=-2:{height}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23"],
                        # ripiego per i file vecchi che il primo tentativo rifiuta: trascodifica diretta
                        ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"],
                    ):
                        process = await asyncio.create_subprocess_exec(
                            self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
                            "-threads", "1", "-filter_threads", "1", "-ignore_editlist", "1", "-i", str(source), *video_args,
                            "-threads:v", "2",
                            "-c:a", "copy", "-use_editlist", "0", "-movflags", "+faststart",
                            "-f", "mp4", "-y", str(temporary),
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                        try:
                            _, error = await asyncio.wait_for(process.communicate(), timeout=300)
                        except asyncio.TimeoutError:
                            process.kill()
                            await process.communicate()
                            raise RuntimeError("Conversione H.264 scaduta (300 s)")
                        if process.returncode == 0 and temporary.is_file() and temporary.stat().st_size > 0:
                            temporary.replace(target)
                            return target
                    raise RuntimeError("Conversione H.264 fallita: " + error[-300:].decode("utf-8", "replace"))
                finally:
                    temporary.unlink(missing_ok=True)
        except (OSError, RuntimeError, ValueError) as exc:
            print("EAC Vision: conversione H.264: " + str(exc)[:300], flush=True)
            return None
