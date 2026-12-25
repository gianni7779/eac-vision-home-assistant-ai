"""Optional EZVIZ speaker output. One explicit choice per track, never used for alarms."""
from __future__ import annotations

from contextlib import ExitStack
import os
import re
import subprocess
import time
from urllib.parse import urlsplit

from controls import FEATURE_CODE


def account_origin(base):
    uri = urlsplit(base)
    if (uri.scheme != "https" or uri.netloc != uri.hostname or uri.path not in ("", "/")
            or uri.query or uri.fragment or not re.fullmatch(
                r"api(?:i(?:[a-z0-9-]{0,58}[a-z0-9])?)?\.(?:ezvizlife|ezviz)\.com", uri.hostname or "")):
        raise ValueError("Origine EZVIZ non valida")
    return uri.hostname


def media(codec, frames, quiet):
    if codec == "aac":
        return frames, quiet, .064
    if codec not in ("pcm_mulaw", "pcm_alaw"):
        raise ValueError("Formato cloud")
    raw = subprocess.run(
        [os.environ.get("EAC_FFMPEG", "/usr/bin/ffmpeg"), "-nostdin", "-v", "error",
         "-protocol_whitelist", "pipe", "-threads", "1", "-f", "aac", "-i", "pipe:0",
         "-ac", "1", "-ar", "8000", "-threads", "1", "-c:a", codec, "-f", codec[4:], "pipe:1"],
        input=b"".join(frames), timeout=10, check=True, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL).stdout
    if not raw:
        raise ValueError("Formato cloud")
    zero = bytes([255 if codec == "pcm_mulaw" else 213])
    return tuple(raw[i:i+160].ljust(160, zero) for i in range(0,len(raw),160)), zero*160, .020


def transmit(host, session, serial, name, frames, quiet, clock, notify):
    """Uses the stock SDK with its normal checks. No unprotected media or login retries."""
    from pyezvizapi.client import EzvizClient
    from pyezvizapi.streaming.talk import open_talk
    if clock.stop.is_set() or time.monotonic() >= clock.limit:
        return "late", ""
    # Keep HA's account, refresh token and any other devices out of this client.
    client = EzvizClient(url=host, token={"api_url":host, "session_id":session},
                         timeout=7, feature_code=FEATURE_CODE)
    started = False
    try:
        with ExitStack() as stack:
            def connect():
                call = open_talk(client, route="relay", serial=serial, channel=1, timeout=7.,
                                 duration_seconds=60., allow_legacy_relay=True)
                return stack.enter_context(call)

            channel = connect()
            opened = time.monotonic()
            codec = channel.audio_format.codec
            blocks, silence, period = media(codec, frames, quiet)
            if clock.stop.is_set():
                return "stopped", ""

            def renew():
                # The SDK limits a single call to 60 s. Rejoin the current position
                # on a scheduled renewal. Never retry a failed write or replay.
                nonlocal opened, channel
                if time.monotonic() - opened < 56.:
                    return
                stack.close()
                if clock.stop.is_set():
                    return
                notify("Ricollegamento…")
                channel = connect()
                opened = time.monotonic()
                if channel.audio_format.codec != codec:
                    raise ValueError("Formato cloud")
                notify("Invio in corso")

            def send(data):
                nonlocal started
                if not clock.stop.is_set():
                    started = True
                    channel.send_audio(data, timeout=2.)

            return clock.stream(name, send, blocks, silence, notify, period, renew)
    except Exception as exc:
        if clock.stop.is_set():
            return "stopped", ""
        if started:
            return "interrupted", "Invio cloud interrotto"
        # Do not expose SDK exceptions, URLs, session identifiers or device numbers.
        if "omitted device media negotiation" in str(exc):
            return "unopened", "Cloud senza protezione richiesta"
        if isinstance(exc, ValueError) and str(exc) == "Formato cloud":
            return "unopened", "Formato cloud non supportato"
        code = re.search(r"selector=\d+, status=(\d{1,10}),", str(exc))
        if code:
            return "unopened", "Cloud rifiutato (" + code[1] + ")"
        return "unopened", "Cloud non disponibile"
    finally:
        client.close_session()
