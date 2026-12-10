"""An already recorded MP4 with a large timestamp jump plays after repair."""
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.environ.get("EAC_AI_APP_DIR", str(Path(__file__).resolve().parents[1] / "eac_vision_ai")))
from mp4_compat import Mp4Compatibility, Mp4Conversion, _boxes, _moov, arrival_clock_file, broken_timeline  # noqa: E402


def movie_duration(path: Path) -> float:
    moov = _moov(path)
    assert moov is not None
    for kind, start, end in _boxes(moov):
        if kind == b"mvhd":
            scale = int.from_bytes(moov[start + 12:start + 16], "big")
            duration = int.from_bytes(moov[start + 16:start + 20], "big")
            return duration / scale
    raise AssertionError("No movie duration")


def corrupt_timestamps(good: Path, broken: Path) -> None:
    """Change MP4 timing tables while keeping every encoded audio/video packet."""
    data = bytearray(good.read_bytes())
    moov = next((a, b) for kind, a, b in _boxes(data) if kind == b"moov")
    changed = set()
    for kind, a, b in _boxes(data, *moov):
        if kind == b"mvhd":
            scale = int.from_bytes(data[a + 12:a + 16], "big")
            data[a + 16:a + 20] = (scale * 2000).to_bytes(4, "big")
            changed.add("movie")
        if kind != b"trak":
            continue
        for mk, ma, mb in _boxes(data, a, b):
            if mk != b"mdia":
                continue
            media = list(_boxes(data, ma, mb))
            handler = next((bytes(data[x + 8:x + 12]) for k, x, y in media if k == b"hdlr"), b"")
            for k, x, y in media:
                if k != b"minf":
                    continue
                for sk, sx, sy in _boxes(data, x, y):
                    if sk != b"stbl":
                        continue
                    for tk, tx, ty in _boxes(data, sx, sy):
                        if tk != b"stts":
                            continue
                        if handler == b"vide":
                            assert int.from_bytes(data[tx + 8:tx + 12], "big") == 1
                            data[tx + 12:tx + 16] = (30_000_000).to_bytes(4, "big")
                            changed.add("video")
                        elif handler == b"soun":
                            data[tx + 12:tx + 16] = (1).to_bytes(4, "big")
                            changed.add("audio")
    assert changed == {"movie", "video", "audio"}
    broken.write_bytes(data)


async def main():
    ffmpeg = os.environ.get("EAC_TEST_FFMPEG") or shutil.which("ffmpeg")
    assert ffmpeg, "FFmpeg not available"
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        source = root / "source.mp4"
        good = root / "good.mp4"
        broken = root / "broken.mp4"
        subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
                        "-t", "3", "-c:v", "libx264", "-preset", "ultrafast", "-g", "15",
                        "-c:a", "aac", "-movflags", "+faststart", "-y", str(source)],
                       check=True, timeout=30)
        subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
                        "-i", str(source), "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
                        "-bsf:v", "setts=pts=PTS+ceil(N/(N+1)):dts=DTS+ceil(N/(N+1))",
                        "-movflags", "+faststart", "-y", str(good)],
                       check=True, timeout=30)
        # The real fault has packet 0 at zero, a large video jump and AAC
        # packets spaced one tick apart. Keep the payload intact while reproducing it.
        corrupt_timestamps(good, broken)
        assert broken_timeline(good) is None
        assert movie_duration(broken) > 600
        assert broken_timeline(broken) is not None
        # recorded before the arrival clock: the timeline keeps the manual latency correction for it
        assert not arrival_clock_file(broken)
        compatibility = Mp4Compatibility(root, ffmpeg)
        assert await compatibility.compatible_path(good) == good
        repaired = await compatibility.compatible_path(broken)
        assert repaired != broken and repaired.is_file()
        assert broken_timeline(repaired) is None
        assert 2.5 < movie_duration(repaired) < 3.5
        assert repaired == await compatibility.compatible_path(broken)
        converted = await Mp4Conversion(root, ffmpeg).converted_path(repaired, 180)
        assert converted is not None and 2.5 < movie_duration(converted) < 3.5
        subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
                        "-i", str(repaired), "-map", "0:v:0", "-map", "0:a:0",
                        "-f", "null", "-"], check=True, timeout=30)
        print("Recording timestamps: broken 30-minute gap repaired to a 3-second playable MP4")


if __name__ == "__main__":
    asyncio.run(main())
