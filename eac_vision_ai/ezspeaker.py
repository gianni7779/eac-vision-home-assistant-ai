"""Operator-initiated camera audio checks. No recordings, microphone or cloud login here."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import time
from ipaddress import ip_address
from urllib.parse import unquote, urlsplit


def lan_client(source, serial):
    # Only use a camera already provisioned with local credentials. No discovery,
    # no alternative credentials, no cloud password and no address from the UI.
    if not re.fullmatch(r"[a-zA-Z0-9]{6,24}", serial):
        return None
    uri = urlsplit(source)
    if uri.scheme != "onvif" or not uri.hostname or not uri.username or not uri.password:
        return None
    ip = ip_address(uri.hostname)
    if ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return None
    from pyezvizapi import HcNetSdkLanEndpoint, HcNetSdkPurePythonClient
    return HcNetSdkPurePythonClient(HcNetSdkLanEndpoint(serial=serial, host=str(ip)),
                                   unquote(uri.password), username=unquote(uri.username), timeout=3.0)


def inspect_level(source, serial, *, change=None):
    """Report only a validated scalar. Never return credentials, identifiers, SDK errors or raw data."""
    try:
        client = lan_client(source, serial)
        if client is None:
            return {}
        info = client.audioout_volume()
        if type(info.volume) is not int or not 0 <= info.volume <= 100:
            return {"state": "unknown"}
        writable = len(info.raw) == 68 and info.raw[:4] == b"\x00\x44\x00\x00"
        result = {"level": info.volume, "writable": writable}
        if change is not None:
            old, target = change
            if (not writable or type(old) is not int or old != info.volume or type(target) is not int
                    or not 1 <= target <= 100 or target == old):
                return result
            # The SDK itself checks the wire layout and reads the complete configuration back.
            updated = client.set_audio_output_volume(target)
            if updated.volume == target and updated.raw == info.raw[:4]+bytes([target])+info.raw[5:]:
                return {"level": target, "confirmed": True, "writable": True}
            return {"state": "unknown"}
        return result
    except ConnectionRefusedError:
        return {"state": "closed"}
    except TimeoutError:
        return {"state": "timeout"}
    except Exception:
        return {"state": "unknown"}


def as_dict(v):
    if isinstance(v, str) and len(v) < 32768:
        try:
            v = json.loads(v)
        except ValueError:
            return {}
    return v if isinstance(v, dict) else {}


def voice_level(page, serial):
    """The camera's alarm warning volume is independent of mic gain and of the intercom."""
    rows = page.get("deviceInfos")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    if rows[0].get("deviceSerial") != serial:
        return None
    cap = as_dict(rows[0].get("supportExt")).get("203")
    if type(cap) not in (int, str) or str(cap) != "1":
        return None
    status = as_dict(as_dict(page.get("STATUS")).get(serial))
    obj = as_dict(as_dict(status.get("optionals")).get("CustomVoice_Volume"))
    value = obj.get("volume")
    if re.fullmatch(r"(?:0|[1-9][0-9]|100)", str(value)):
        return int(value)
    return None


def talk_level(payload):
    rows = payload.get("data")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    choices = [r for r in rows if r.get("audioType") == "talk"]
    if len(choices) != 1 or choices[0].get("bSupport") is not True:
        return None
    level = choices[0].get("volume")
    return level if type(level) is int and 1 <= level <= 100 else None


def aac_frames(wav):
    """One bounded, synthetic signal for the independent LAN test."""
    from pyezvizapi.streaming.local.hcnetsdk.talk import iter_hcnetsdk_talk_aac_frames
    proc = subprocess.run([os.environ.get("EAC_FFMPEG", "/usr/bin/ffmpeg"), "-nostdin", "-v", "error",
                           "-f", "wav", "-i", "pipe:0", "-ac", "1", "-ar", "16000", "-c:a", "aac",
                           "-profile:a", "aac_low", "-b:a", "32k", "-f", "adts", "pipe:1"],
                          input=wav, timeout=4, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return list(iter_hcnetsdk_talk_aac_frames(io.BytesIO(proc.stdout)))[:46]


def talk_error(exc):
    # The SDK may include device details. Return fixed, non-identifying messages only.
    if isinstance(exc, TimeoutError):
        return "nessuna risposta in tempo"
    if isinstance(exc, ConnectionRefusedError):
        return "collegamento rifiutato"
    message = str(exc)
    if "does not report the supported" in message:
        return "formato di chiamata incompatibile con AAC 16 kHz"
    if "does not match the selected camera" in message:
        return "associazione della telecamera da controllare"
    if "format query refused" in message:
        return "lettura del formato rifiutata dalla telecamera"
    if "refused (status" in message:
        return "apertura della chiamata rifiutata dalla telecamera"
    if isinstance(exc, OSError):
        return "collegamento locale interrotto"
    if isinstance(exc, (ImportError, AttributeError, TypeError)):
        return "modulo voce non disponibile"
    return "chiamata locale non disponibile"


def check_talk(source, serial):
    try:
        client = lan_client(source, serial)
        if client is None:
            return False, "dati locali non disponibili"
        with client.open_talk(voice_channel=1, timeout=4., duration_seconds=6.):
            pass
        return True, "chiamata AAC aperta e chiusa senza inviare audio"
    except Exception as exc:
        return False, talk_error(exc)


def lan_test(source, serial, wav, stop):
    count = 0
    try:
        client = lan_client(source, serial)
        frames = aac_frames(wav)
        if client is None or not frames or stop.is_set():
            return False, "Prova locale annullata"
        with client.open_talk(voice_channel=1, timeout=3., duration_seconds=10.) as channel:
            start = time.monotonic()
            for frame in frames:
                if stop.is_set() or time.monotonic()-start >= 2.94:
                    break
                channel.send_audio(frame)
                count += 1
                if stop.wait(max(0, start + count * .064 - time.monotonic())):
                    break
        return count == len(frames), f"EZVIZ LAN · {count} blocchi AAC inviati · sessione chiusa"
    except Exception as exc:
        if count:
            return False, f"EZVIZ LAN · sessione interrotta dopo {count} blocchi. Nessuna ripetizione."
        return False, "EZVIZ LAN · " + talk_error(exc) + ". Nessuna ripetizione."

