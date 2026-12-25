"""Operator-initiated camera audio checks. No recordings, microphone or cloud login here."""
from __future__ import annotations

import io
from functools import lru_cache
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


def talk_mode(page,serial):
    status=as_dict(as_dict(page.get("STATUS")).get(serial))
    obj=as_dict(as_dict(status.get("optionals")).get("talkMode"))
    if str(obj.get("mode")) in ("0","1"):
        return int(obj["mode"])
    return None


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


def aac_frames(wav=None, *, voice=None):
    """AAC-LC, mono 16 kHz. Only local inputs, no playlists or network resources."""
    from pyezvizapi.streaming.local.hcnetsdk.talk import iter_hcnetsdk_talk_aac_frames
    if voice is not None:
        fmt = {".m4a":"mov",".mp3":"mp3",".wav":"wav"}[voice.suffix]
        args = ["-protocol_whitelist", "file", "-f", fmt, "-i", str(voice)]
    else:
        args = ["-protocol_whitelist", "pipe", "-f", "wav", "-i", "pipe:0"]
    proc = subprocess.run([os.environ.get("EAC_FFMPEG", "/usr/bin/ffmpeg"), "-nostdin", "-v", "error",
                           *args, "-t", "60", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "aac",
                           "-profile:a", "aac_low", "-b:a", "32k", "-f", "adts", "pipe:1"],
                          input=wav, timeout=5, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return tuple(iter_hcnetsdk_talk_aac_frames(io.BytesIO(proc.stdout)))


@lru_cache(maxsize=4)
def alarm_frames(seconds, sweep=False):
    from controls import alarm_wave
    return aac_frames(alarm_wave(seconds, sweep))[:int(seconds/.064)]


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
        result = re.search(r"refused \(status ([0-9]{1,10}), detail ([0-9]{1,10})\)", message)
        code = (" ("+result[1]+"/"+result[2]+")") if result else ""
        return "apertura della chiamata rifiutata dalla telecamera" + code
    if isinstance(exc, OSError):
        return "collegamento locale interrotto"
    if isinstance(exc, (ImportError, AttributeError, TypeError)):
        return "modulo voce non disponibile"
    return "chiamata locale non disponibile"


@lru_cache(maxsize=1)
def quiet_frames():
    import wave
    wav=io.BytesIO()
    with wave.open(wav,"wb") as file:
        file.setparams((1,2,16000,0,"NONE","NONE"))
        file.writeframes(bytes(16384))
    frames=aac_frames(wav.getvalue())[:8]
    if len(frames)!=8:
        raise ValueError("Formato audio non valido")
    return frames


def check_talk(source, serial):
    import threading
    # Some cameras lost the video stream shortly after an empty call.
    # Always submit valid silent frames and close the channel cleanly.
    try:
        frames=quiet_frames()
        outcome, info = transmit(source,serial,frames,threading.Event(),time.monotonic()+4)
        if outcome=="sent":
            return True,"8 blocchi di silenzio digitale inviati · sessione chiusa"
        return False,info
    except Exception as exc:
        return False,talk_error(exc)


def transmit(source, serial, frames, stop, deadline, *, retry=False, on_first=None, group_send=None):
    """One thread owns one call. A frame attempted is never safe to re-send.
    Returns (outcome, diagnostic). Only 'unopened' permits a different route.
    """
    sent = 0
    attempted = False
    if not frames:
        return "unopened", "Nessun blocco audio"
    for attempt in range(2 if retry else 1):
        try:
            if stop.is_set() or time.monotonic() >= deadline:
                return "stopped", "Voce arrestata"
            client = lan_client(source, serial)
            if client is None:
                return "unopened", "EZVIZ LAN non disponibile"
            with client.open_talk(voice_channel=1, timeout=3., duration_seconds=max(70., deadline-time.monotonic())) as channel:
                if group_send is not None:
                    # The group owns its pre-roll and pacing. Never retry a partially played track.
                    attempted = True
                    return group_send(channel.send_audio)
                if stop.is_set() or time.monotonic() >= deadline:
                    # The stop may race the handshake. Some cameras lose the live
                    # feed after a completely empty call. Never send an alarm frame.
                    attempted = True
                    channel.send_audio(bytes.fromhex("fff16040017ffc01182007"))
                    return "stopped", "Voce arrestata"
                start = time.monotonic()
                for frame in frames:
                    if stop.is_set() or time.monotonic() >= deadline:
                        break
                    attempted = True
                    channel.send_audio(frame)
                    sent += 1
                    if sent == 1 and on_first:
                        on_first()
                    target = min(deadline,start+sent*.064)
                    if stop.wait(max(0, target-time.monotonic())):
                        break
                    # Never burst after a stalled write.
                    if time.monotonic() - target > .064:
                        start = time.monotonic() - sent*.064
                if sent == len(frames) and not stop.is_set():
                    stop.wait(min(.3,max(0.,deadline-time.monotonic())))
            state = "sent" if sent == len(frames) else "stopped"
            return state, f"EZVIZ LAN · {sent} blocchi AAC inviati · sessione chiusa"
        except Exception as exc:
            if attempted:
                return "interrupted", f"EZVIZ LAN · interruzione dopo {sent} blocchi. Nessuna ripetizione."
            reason = talk_error(exc)
            if (retry and not attempt and ("rifiutata dalla telecamera" in reason or isinstance(exc, OSError))
                    and time.monotonic()+1 < deadline and not stop.wait(.65)):
                continue
            return "unopened", "EZVIZ LAN · "+reason


def lan_test(source, serial, wav, stop):
    try:
        frames = aac_frames(wav)[:46]
        result, msg = transmit(source,serial,frames,stop,time.monotonic()+8)
        return result=="sent", msg
    except Exception:
        return False, "Preparazione del formato AAC non riuscita"


def tone_symbol(pcm):
    """Classify a 100 ms window immediately. Do not retain samples, FFTs or speech."""
    import numpy as np
    v = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    if len(v)!=800:
        return 0
    v -= v.mean()
    if float(v @ v) < 800*16**2:
        return 0
    power = abs(np.fft.rfft(v*np.hanning(800)))**2
    total = max(1., power[25:345].sum())
    a, b = power[80:85].sum()/total, power[116:121].sum()/total
    if a > .07 and a > 5*b:
        return 1
    if b > .07 and b > 5*a:
        return 2
    return -1


def tone_result(symbols):
    # Six half-second slots, alternating 820 / 1180 Hz. Require at least
    # five consecutive slots, rejecting one-frequency noises and speech.
    hits = 0
    for start in range(max(0,len(symbols)-24)):
        n=0
        for slot in range(6):
            pos = start+5*slot
            if len(symbols)<pos+5 or not any(symbols[p:p+3] == [1+slot%2]*3 for p in range(pos,pos+3)):
                break
            n+=1
        hits=max(hits,n)
    if hits>=5:
        return f"Sequenza rilevata dal microfono ({hits}/6 toni)"
    if sum(1 for x in symbols if x) < 3:
        return "Esito inconcludente, microfono senza segnale utile"
    return f"Sequenza non confermata dal microfono ({hits}/6 toni, esito inconcludente)"


async def measured_test(source, serial, wav, stop, stream):
    import asyncio
    if not re.fullmatch(r"[a-zA-Z0-9_-]+",stream):
        return False, "Sorgente locale non disponibile"
    ffmpeg = os.environ.get("EAC_FFMPEG", "/usr/bin/ffmpeg")
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-nostdin","-loglevel","error","-rtsp_transport","tcp","-allowed_media_types","audio",
        "-analyzeduration","300000","-probesize","32768","-i","rtsp://127.0.0.1:18554/"+stream,
        "-map","0:a:0","-t","10","-ac","1","-ar","8000","-f","s16le","pipe:1",
        stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,limit=4096)
    symbols=[]
    ready=asyncio.Event()
    async def monitor():
        try:
            while len(symbols)<100:
                symbols.append(tone_symbol(await proc.stdout.readexactly(1600)))
                if len(symbols)==6:
                    ready.set()
        except asyncio.IncompleteReadError:
            pass
    reader=asyncio.create_task(monitor())
    try:
        try:
            await asyncio.wait_for(ready.wait(),4)
        except TimeoutError:
            return False, "Microfono non disponibile. Nessun tono inviato."
        if stop.is_set() or reader.done():
            return False, "Verifica interrotta prima della prova"
        offset=len(symbols)
        sent, detail = await asyncio.to_thread(lan_test,source,serial,wav,stop)
        if not sent:
            return False,detail
        try:
            await asyncio.wait_for(reader,2.4)
        except TimeoutError:
            pass
        return True,detail+" · "+tone_result(symbols[offset:])
    finally:
        reader.cancel()
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await asyncio.gather(reader,return_exceptions=True)
        await proc.communicate()
