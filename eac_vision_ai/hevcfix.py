"""Repair HLS init segments of cameras whose SDP lies about the HEVC stream.

Some EZVIZ cameras announce 2560x1440 parameter sets in RTSP SDP while the
frames really carry 1920x1080 ones. Browsers adapt, but the iPhone player sizes
the picture from the init segment and paints the missing area green. We take
the real VPS/SPS/PPS from the first video fragment and rebuild the init.
"""
from __future__ import annotations

import re
import struct

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}
HEVC_ENTRIES = {b"hvc1", b"hev1"}


def unescape(nal: bytes) -> bytes:
    return re.sub(b"\x00\x00\x03", b"\x00\x00", nal)


class Bits:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def bit(self) -> int:
        byte = self.data[self.pos >> 3]
        value = (byte >> (7 - (self.pos & 7))) & 1
        self.pos += 1
        return value

    def bits(self, count: int) -> int:
        value = 0
        for _ in range(count):
            value = value << 1 | self.bit()
        return value

    def ue(self) -> int:
        zeros = 0
        while self.bit() == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("SPS non valido")
        return (1 << zeros) - 1 + self.bits(zeros)


def sps_info(sps: bytes) -> dict:
    """Profile/tier/level bytes and display size of an HEVC SPS NAL."""
    raw = unescape(sps)
    reader = Bits(raw[2:])
    reader.bits(4)
    sub_layers = reader.bits(3)
    reader.bits(1)
    ptl_start = reader.pos // 8
    reader.bits(96)
    present = [(reader.bit(), reader.bit()) for _ in range(sub_layers)]
    if sub_layers:
        reader.bits(2 * (8 - sub_layers))
    for profile, level in present:
        reader.bits(88 if profile else 0)
        reader.bits(8 if level else 0)
    reader.ue()
    chroma = reader.ue()
    if chroma == 3:
        reader.bit()
    width, height = reader.ue(), reader.ue()
    if reader.bit():
        left, right, top, bottom = reader.ue(), reader.ue(), reader.ue(), reader.ue()
        sub_w = 2 if chroma in (1, 2) else 1
        sub_h = 2 if chroma == 1 else 1
        width -= sub_w * (left + right)
        height -= sub_h * (top + bottom)
    ptl = raw[2 + ptl_start:2 + ptl_start + 12]
    return {"width": width, "height": height, "ptl": ptl, "level": ptl[11]}


def boxes(data: bytes):
    pos = 0
    while pos + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        header = 8
        if size == 1:
            size, header = struct.unpack(">Q", data[pos + 8:pos + 16])[0], 16
        elif size == 0:
            size = len(data) - pos
        if size < header or pos + size > len(data):
            raise ValueError("box MP4 non valida")
        yield kind, data[pos + header:pos + size]
        pos += size


def box(kind: bytes, content: bytes) -> bytes:
    return struct.pack(">I4s", len(content) + 8, kind) + content


def hvcc_nals(hvcc: bytes) -> dict[int, bytes]:
    nals, pos = {}, 23
    for _ in range(hvcc[22]):
        kind, count = hvcc[pos] & 0x3F, struct.unpack(">H", hvcc[pos + 1:pos + 3])[0]
        pos += 3
        for _ in range(count):
            length = struct.unpack(">H", hvcc[pos:pos + 2])[0]
            nals.setdefault(kind, hvcc[pos + 2:pos + 2 + length])
            pos += 2 + length
    return nals


def init_parameter_sets(init: bytes) -> dict[int, bytes]:
    found: dict[int, bytes] = {}

    def walk(data: bytes):
        for kind, content in boxes(data):
            if kind in CONTAINERS:
                walk(content)
            elif kind == b"stsd":
                walk(content[8:])
            elif kind in HEVC_ENTRIES:
                for child, value in boxes(content[78:]):
                    if child == b"hvcC":
                        found.update(hvcc_nals(value))
    walk(init)
    return found


def fragment_parameter_sets(fragment: bytes) -> dict[int, bytes]:
    """VPS/SPS/PPS carried inside the first video samples (4-byte NAL lengths)."""
    found: dict[int, bytes] = {}
    for kind, content in boxes(fragment):
        if kind != b"mdat":
            continue
        pos = 0
        while pos + 4 <= len(content) and len(found) < 3:
            length = struct.unpack(">I", content[pos:pos + 4])[0]
            if length <= 0 or pos + 4 + length > len(content):
                break
            nal = content[pos + 4:pos + 4 + length]
            nal_type = (nal[0] >> 1) & 0x3F
            if nal_type in (32, 33, 34):
                found.setdefault(nal_type, nal)
            pos += 4 + length
    return found


def has_parameter_sets(fragment: bytes) -> bool:
    """True when the fragment carries VPS, SPS and PPS (so the real size can be read)."""
    try:
        found = fragment_parameter_sets(fragment)
    except (ValueError, IndexError, struct.error):
        return False
    return all(kind in found for kind in (32, 33, 34))


def needed_fix(init: bytes, fragment: bytes) -> dict[int, bytes] | None:
    """The real parameter sets, only when they differ in size from the init ones."""
    try:
        announced, real = init_parameter_sets(init), fragment_parameter_sets(fragment)
        if not all(kind in real for kind in (32, 33, 34)) or 33 not in announced:
            return None
        a, r = sps_info(announced[33]), sps_info(real[33])
    except (ValueError, IndexError, struct.error):
        return None
    if (a["width"], a["height"]) == (r["width"], r["height"]):
        return None
    return real


def rebuild_hvcc(old: bytes, nals: dict[int, bytes]) -> bytes:
    info = sps_info(nals[33])
    out = bytearray(old[:23])
    out[1:13] = info["ptl"]
    out[22] = 3
    for kind in (32, 33, 34):
        out += bytes([0x80 | kind]) + struct.pack(">HH", 1, len(nals[kind])) + nals[kind]
    return bytes(out)


def fix_init(init: bytes, nals: dict[int, bytes]) -> bytes:
    info = sps_info(nals[33])
    width, height = info["width"], info["height"]

    def entry(content: bytes) -> bytes:
        head = bytearray(content[:78])
        head[24:28] = struct.pack(">HH", width, height)
        children = b"".join(box(kind, rebuild_hvcc(value, nals) if kind == b"hvcC" else value)
                            for kind, value in boxes(content[78:]))
        return bytes(head) + children

    def tkhd(content: bytes) -> bytes:
        offset = 88 if content[0] == 1 else 76
        data = bytearray(content)
        data[offset:offset + 8] = struct.pack(">II", width << 16, height << 16)
        return bytes(data)

    def walk(data: bytes, video: bool = False) -> bytes:
        out = b""
        for kind, content in boxes(data):
            if kind == b"trak":
                content = walk(content, any(tag in content for tag in HEVC_ENTRIES))
            elif kind in CONTAINERS:
                content = walk(content, video)
            elif kind == b"stsd":
                content = content[:8] + walk(content[8:], video)
            elif kind in HEVC_ENTRIES:
                content = entry(content)
            elif kind == b"tkhd" and video:
                content = tkhd(content)
            out += box(kind, content)
        return out

    return walk(init)


def fix_codecs(playlist: str, nals: dict[int, bytes]) -> str:
    level = sps_info(nals[33])["level"]
    return re.sub(r"((?:hvc1|hev1).[^\",]*?\.L)\d+", lambda m: m.group(1) + str(level), playlist)
