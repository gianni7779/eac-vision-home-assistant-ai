"""Reproduce and repair a segmented MP4 whose audio edit list hides all samples."""
import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.environ.get("EAC_AI_APP_DIR", str(Path(__file__).resolve().parents[1] / "eac_vision_ai")))
from mp4_compat import Mp4Compatibility, _boxes, needs_audio_edit_fix, recorded_audio_samples  # noqa: E402


def audio_samples(ffmpeg: str, path: Path) -> int:
    result = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-v", "info", "-i", str(path),
                             "-map", "0:a:0", "-vn", "-af", "volumedetect", "-f", "null", "-"],
                            capture_output=True, timeout=30, check=True)
    counts = re.findall(rb"n_samples: (\d+)", result.stderr)
    return max(map(int, counts), default=0)


def break_audio_edit_list(path: Path) -> None:
    data = bytearray(path.read_bytes())
    for kind, a, b in _boxes(data):
        if kind != b"moov":
            continue
        for tk, ta, tb in _boxes(data, a, b):
            if tk != b"trak":
                continue
            children = list(_boxes(data, ta, tb))
            audio = any(mk == b"hdlr" and data[ma + 8:ma + 12] == b"soun"
                        for k, x, y in children if k == b"mdia"
                        for mk, ma, mb in _boxes(data, x, y))
            if not audio:
                continue
            for k, x, y in children:
                if k != b"edts":
                    continue
                for ek, ex, ey in _boxes(data, x, y):
                    if ek == b"elst" and data[ex] == 0 and ex + 20 <= ey:
                        data[ex + 8:ex + 12] = (4_000_000_000).to_bytes(4, "big")
                        data[ex + 12:ex + 16] = (1_000_000_000).to_bytes(4, "big")
                        path.write_bytes(data)
                        return
    raise AssertionError("Audio edit list not found in generated MP4")


async def main():
    ffmpeg = os.environ.get("EAC_TEST_FFMPEG") or shutil.which("ffmpeg")
    assert ffmpeg, "FFmpeg not available"
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        source = root / "bad.mp4"
        subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error",
                        "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=15",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
                        "-t", "2", "-c:v", "mpeg4", "-q:v", "5", "-c:a", "aac",
                        "-movflags", "+faststart", "-y", str(source)], check=True, timeout=30)
        assert recorded_audio_samples(source) is True
        assert audio_samples(ffmpeg, source) > 0
        break_audio_edit_list(source)
        assert needs_audio_edit_fix(source)
        assert audio_samples(ffmpeg, source) == 0
        repaired = await Mp4Compatibility(root, ffmpeg).compatible_path(source)
        assert repaired != source and repaired.is_file()
        assert not needs_audio_edit_fix(repaired)
        assert recorded_audio_samples(repaired) is True
        assert audio_samples(ffmpeg, repaired) > 0
        content = repaired.read_bytes()
        assert content.find(b"moov") < content.find(b"mdat")
        subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-i", str(repaired),
                        "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-f", "segment",
                        "-segment_time", "1", "-reset_timestamps", "1",
                        "-segment_format_options", "movflags=+faststart:use_editlist=0",
                        str(root / "new-%02d.mp4")], check=True, timeout=30)
        new_clips = sorted(root.glob("new-*.mp4"))
        assert new_clips
        first = new_clips[0].read_bytes()
        assert first.find(b"moov") < first.find(b"mdat")
        assert not needs_audio_edit_fix(new_clips[0])
        assert audio_samples(ffmpeg, new_clips[0]) > 0
        print("Recording audio: damaged edit list repaired, sound decodes, faststart works")


if __name__ == "__main__":
    asyncio.run(main())
