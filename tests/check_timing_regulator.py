"""Recordings timed by the packet arrival clock play smoothly and stay in sync after the timing filter.

A camera captures at a steady pace but delivers late and in bursts: frames in groups of three, the key frame of
every group up to 180 ms late with the two frames queued behind it, audio in pairs. Every now and then packets
are missing. The recorder stamps packets with the arrival clock and regularises both tracks while recording;
the recordings of the earlier versions are regularised when they are played, from the complete file. The check
builds such recordings with the real FFmpeg, applies both filters and compares the result with the capture
times it started from.
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.environ.get("EAC_AI_APP_DIR", str(Path(__file__).resolve().parents[1] / "eac_vision_ai")))
from mp4_compat import (AUDIO_TIMING, Mp4Compatibility, VIDEO_TIMING, arrival_clock_file,  # noqa: E402
                        jittery_timeline)

FPS = 15
VIDEO_STEP = 1 / FPS       # seconds: one frame
AUDIO_STEP = 1024 / 16000  # seconds: one AAC packet
# how the camera delivers: frames and audio packets 0 to 46 ms late, each one differently (ticks of a 90 kHz
# track and of a 16 kHz track); the key frame of every group of frames 160 ms late with two frames queued behind
# it (they arrive 3 ms after it, one another)
FRAMES = "2070*(1+sin(N*1.3))"
KEY_FRAME = "eq(mod(N,60),0)*14400+eq(mod(N,60),1)*8700+eq(mod(N,60),2)*3000"
AUDIO = "736*(0.5+0.5*cos(N*1.3))"   # audio packet 0 arrives with no delay, like frame 0


def run(ffmpeg: str, *args: str) -> None:
    subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *args],
                   check=True, timeout=120)


def packets(ffmpeg: str, path: Path, kind: str) -> list[float]:
    probe = next((candidate for candidate in (Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix),
                                              Path(ffmpeg).with_name("ffprobe")) if candidate.is_file()),
                 None) or shutil.which("ffprobe")
    assert probe, "ffprobe not available"
    out = subprocess.run([probe, "-v", "error", "-select_streams", kind, "-show_packets",
                          "-show_entries", "packet=dts_time", "-of", "json", str(path)],
                         check=True, timeout=60, capture_output=True, text=True).stdout
    return sorted(float(p["dts_time"]) for p in json.loads(out)["packets"])


def lines(times: list[float], step: float, first: int, last: int | None = None) -> tuple[float, float]:
    """Where the track's line lies (seconds) and how far the packets leave it (ms) between two packets."""
    levels = [t - i * step for i, t in enumerate(times)][first:last]
    return sum(levels) / len(levels), 1000 * (max(levels) - min(levels))


def arrival_delays(video_hole: tuple[int, int], audio_hole: tuple[int, int]) -> tuple[str, str]:
    """Setts expressions that delay each packet of a regular recording the way the camera does, and drop packets."""
    first, count = video_hole
    video = (f"(gte(mod(N,60),3)*({FRAMES})+lt(mod(N,60),3)*gte(N,60)*({KEY_FRAME})"
             f"+gte(N,{first})*{count * 6000})")
    first, count = audio_hole
    return video, f"({AUDIO}+gte(N,{first})*{count * 1024})"


async def scenario(ffmpeg: str, root: Path, seconds: int, video_hole: tuple[int, int], audio_hole: tuple[int, int]) -> None:
    smooth, jittery, regular = root / f"smooth{seconds}.mp4", root / f"jittery{seconds}.mp4", root / f"regular{seconds}.mp4"
    run(ffmpeg, "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={FPS}", "-f", "lavfi", "-i",
        "sine=frequency=440:sample_rate=16000", "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
        "-g", "60", "-c:a", "aac", "-ac", "1", "-video_track_timescale", "90000", str(smooth))
    video, audio = arrival_delays(video_hole, audio_hole)
    # every packet gets the time it reaches the recorder; frame 0 and audio packet 0 get there together
    run(ffmpeg, "-ignore_editlist", "1", "-i", str(smooth), "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
        "-bsf:v", f"setts=pts='PTS+{video}':dts='DTS+{video}'",
        "-bsf:a", f"setts=pts='PTS+{audio}':dts='DTS+{audio}'",
        "-use_editlist", "0", "-movflags", "+faststart", str(jittery))
    assert not jittery_timeline(smooth) and not arrival_clock_file(smooth)
    assert jittery_timeline(jittery) and arrival_clock_file(jittery), "camera-like delivery was not reproduced"
    # the timeline gives these recordings the fixed one-second latency, not the manual correction
    run(ffmpeg, "-i", str(jittery), "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
        "-bsf:v", VIDEO_TIMING, "-bsf:a", AUDIO_TIMING, "-use_editlist", "0", "-movflags", "+faststart", str(regular))
    assert arrival_clock_file(regular)
    compatibility = Mp4Compatibility(root, ffmpeg)
    repaired = await asyncio.wait_for(compatibility.compatible_path(jittery), 180)
    assert repaired != jittery and repaired.is_file(), "grouped recording was not regularised"
    assert repaired == await compatibility.compatible_path(jittery)

    source_video, source_audio = packets(ffmpeg, jittery, "v:0"), packets(ffmpeg, jittery, "a:0")
    video_first, video_missing = video_hole
    audio_first, audio_missing = audio_hole
    reference = (lines(source_video, VIDEO_STEP, 0, video_first)[0] - lines(source_audio, AUDIO_STEP, 0, audio_first)[0])

    # 1. regularised while recording: the filter only knows the packets seen so far
    video, audio = packets(ffmpeg, regular, "v:0"), packets(ffmpeg, regular, "a:0")
    assert not jittery_timeline(regular)
    assert len(video) == seconds * FPS and len(audio) == len(source_audio), "packets were lost or invented"
    for name, times, step, first, missing in (("video", video, VIDEO_STEP, video_first, video_missing),
                                              ("audio", audio, AUDIO_STEP, audio_first, audio_missing)):
        steps = [b - a for a, b in zip(times[30:], times[31:])]
        # a key frame arriving 160 ms late lasts a few milliseconds more (well under a screen refresh), no more
        assert all(.8 * step <= value <= 1.2 * step for index, value in enumerate(steps) if index + 30 != first - 1), \
            f"{name} does not advance at the capture pace"
        # a whole number of steps (the packet after a hole has its own delay: at worst one step too short or long)
        assert (missing + .3) * step <= steps[first - 31] <= (missing + 1.7) * step, f"{name} hole has the wrong length"
    # audio and video keep the relation they had on arrival (both follow the average arrival delay the same way)
    before = lines(video, VIDEO_STEP, 30, video_first)[0] - lines(audio, AUDIO_STEP, 30, audio_first)[0]
    assert abs(before - reference) < .02, f"audio and video drifted apart: {1000 * (before - reference):.0f} ms"
    after = lines(video, VIDEO_STEP, video_first + 40)[0] - lines(audio, AUDIO_STEP, audio_first + 40)[0] \
        - video_missing * VIDEO_STEP + audio_missing * AUDIO_STEP
    assert abs(after - reference) < .04, f"audio and video drifted apart after the holes: {1000 * (after - reference):.0f} ms"
    run(ffmpeg, "-i", str(regular), "-map", "0:v:0", "-map", "0:a:0", "-enc_time_base", "1:90000", "-f", "null", "-")

    # 2. regularised later from the complete file: the line is the capture pace and jumps only where packets are missing
    video, audio = packets(ffmpeg, repaired, "v:0"), packets(ffmpeg, repaired, "a:0")
    assert not jittery_timeline(repaired)
    assert len(video) == seconds * FPS and len(audio) == len(source_audio), "packets were lost or invented"
    assert abs(video[0] - audio[0]) < .002, "video and audio do not start together"
    for name, times, step, first, missing in (("video", video, VIDEO_STEP, video_first, video_missing),
                                              ("audio", audio, AUDIO_STEP, audio_first, audio_missing)):
        early, late = lines(times, step, 2, first), lines(times, step, first + 1)
        assert max(early[1], late[1]) < 6, f"{name} is not straight ({early[1]:.1f}, {late[1]:.1f} ms)"
        assert abs(late[0] - early[0] - missing * step) < .006, f"{name} hole has the wrong length"
    # audio and video keep, hole after hole, the relation they had on arrival
    for first, last in ((2, video_first), (video_first + 1, None)):
        together = lines(audio, AUDIO_STEP, first + audio_first - video_first, None if last is None else last + audio_first - video_first)[0] \
            - lines(video, VIDEO_STEP, first, last)[0] - (audio_missing * AUDIO_STEP - video_missing * VIDEO_STEP if last is None else 0)
        assert abs(together) < .02, f"audio and video are not in sync: {1000 * together:.0f} ms"
    assert abs(video[-1] + VIDEO_STEP - video[0] - seconds - video_missing * VIDEO_STEP) < .05, "length changed"
    run(ffmpeg, "-i", str(repaired), "-map", "0:v:0", "-map", "0:a:0", "-enc_time_base", "1:90000", "-f", "null", "-")
    print(f"Recording timing ({seconds} s, {video_missing} frames and {audio_missing} audio packets missing): "
          f"regular while recording, straight and in sync when regularised later "
          f"({1000 * (lines(audio, AUDIO_STEP, 2, audio_first)[0] - lines(video, VIDEO_STEP, 2, video_first)[0]):.0f} ms)")


async def main() -> None:
    ffmpeg = os.environ.get("EAC_TEST_FFMPEG") or shutil.which("ffmpeg")
    assert ffmpeg, "FFmpeg not available"
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        await scenario(ffmpeg, root, 20, video_hole=(100, 3), audio_hole=(105, 5))
        await scenario(ffmpeg, root, 60, video_hole=(450, 15), audio_hole=(470, 8))


if __name__ == "__main__":
    asyncio.run(main())
