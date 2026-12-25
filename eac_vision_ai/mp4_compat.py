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


def _audio_tracks(moov: bytes, handler: bytes = b"soun"):
    for kind, a, b in _boxes(moov):
        if kind != b"trak":
            continue
        children = list(_boxes(moov, a, b))
        for media_kind, ma, mb in children:
            if media_kind != b"mdia":
                continue
            media = list(_boxes(moov, ma, mb))
            if any(k == b"hdlr" and moov[x + 8:x + 12] == handler
                   for k, x, y in media if x + 12 <= y):
                yield children, media


def recorded_audio_samples(path: Path) -> bool | None:
    return recorded_samples(path, b"soun")


def recorded_samples(path: Path, handler: bytes) -> bool | None:
    """A finished MP4 must contain actual samples for the requested track."""
    moov = _moov(path)
    if moov is None:
        return None
    for _, media in _audio_tracks(moov, handler):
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


def _sample_timing(moov: bytes):
    """Yield the handler, codec, media timescale and stts runs of each MP4 track."""
    for kind, a, b in _boxes(moov):
        if kind != b"trak":
            continue
        for child, ca, cb in _boxes(moov, a, b):
            if child != b"mdia":
                continue
            media = list(_boxes(moov, ca, cb))
            handler = next((moov[x + 8:x + 12] for k, x, y in media
                            if k == b"hdlr" and x + 12 <= y), b"")
            header = next(((x, y) for k, x, y in media if k == b"mdhd"), None)
            if not header:
                continue
            x, y = header
            scale_at = x + (20 if moov[x] == 1 else 12)
            if scale_at + 4 > y:
                continue
            timescale = int.from_bytes(moov[scale_at:scale_at + 4], "big")
            if timescale <= 0:
                continue
            for k, x, y in media:
                if k != b"minf":
                    continue
                for sk, sx, sy in _boxes(moov, x, y):
                    if sk != b"stbl":
                        continue
                    codec = next((moov[tx + 12:tx + 16] for tk, tx, ty in _boxes(moov, sx, sy)
                                  if tk == b"stsd" and tx + 16 <= ty), b"")
                    for tk, tx, ty in _boxes(moov, sx, sy):
                        if tk != b"stts" or tx + 8 > ty:
                            continue
                        count = min(int.from_bytes(moov[tx + 4:tx + 8], "big"), 10000)
                        runs = []
                        for offset in range(tx + 8, min(ty, tx + 8 + count * 8), 8):
                            if offset + 8 <= ty:
                                runs.append((int.from_bytes(moov[offset:offset + 4], "big"),
                                             int.from_bytes(moov[offset + 4:offset + 8], "big")))
                        yield handler, codec, timescale, runs


def broken_timeline(path: Path) -> tuple[int, bool] | None:
    """Find the FFmpeg segmenter fault: one frame at zero, then a multi-hour gap.

    Returns the video packet duration and whether AAC packet times also need
    reconstruction. Normal recordings require only a small moov read.
    """
    moov = _moov(path)
    if moov is None:
        return None
    duration = 0
    for kind, x, y in _boxes(moov):
        if kind != b"mvhd":
            continue
        version = moov[x]
        scale_at = x + (20 if version == 1 else 12)
        width = 8 if version == 1 else 4
        if scale_at + 4 + width <= y:
            scale = int.from_bytes(moov[scale_at:scale_at + 4], "big")
            if scale:
                duration = int.from_bytes(moov[scale_at + 4:scale_at + 4 + width], "big") / scale
        break
    video_step = None
    video_timescale = 0
    bad_audio = False
    jump = 0
    for handler, codec, timescale, runs in _sample_timing(moov):
        if handler == b"vide":
            normal = [(count, delta) for count, delta in runs if count > 0 and 0 < delta < timescale]
            if normal and runs and runs[0][0] == 1:
                video_step = max(normal)[1]
                video_timescale = timescale
                jump = runs[0][1]
        elif handler == b"soun" and codec == b"mp4a":
            total = sum(count for count, _ in runs)
            too_short = sum(count for count, delta in runs if delta < 128)
            bad_audio = total > 0 and too_short > total / 2
    if not video_step or jump <= max(2 * video_timescale, 10 * video_step):
        return None
    return (video_step, bad_audio) if bad_audio or duration > 120 else None


TIMING_GAIN = 0.05      # durante la registrazione: parte della differenza dall'arrivo corretta a ogni pacchetto
FILE_GAIN = 0.01        # sul file completo la retta è già misurata: conta solo levigare il rumore
TIMING_LIMIT = 2.4      # ritardo di tanti passi = fotogrammi mancati davvero (un fotogramma-chiave in ritardo arriva a 2.3)
AUDIO_TIMING_LIMIT = 2.2    # per l'audio una coppia trascinata dal fotogramma-chiave arriva quasi a due passi di ritardo
TIMING_FLOOR = 0.5      # la correzione non può allargare o stringere il passo oltre metà


def _staircase(jumps: list[tuple[int, float]], argument: str) -> str:
    """Espressione FFmpeg: 0 prima del primo buco, poi il tempo complessivo mancato (secondi)."""
    text = f"{jumps[-1][1]:.9g}"
    for k in range(len(jumps) - 2, -1, -1):
        text = f"if(lt({argument},{jumps[k + 1][0]}),{jumps[k][1]:.9g},{text})"
    return f"if(lt({argument},{jumps[0][0]}),0,{text})"


def regular_timing(gain: float, limit: float, floor: float, start: int = 8,
                   known: tuple[float, float, list[tuple[int, float]]] | None = None) -> str:
    """Filtro FFmpeg (setts): fotogrammi o audio a ritmo regolare, agganciati all'orologio di arrivo.

    La telecamera riprende a ritmo costante ma consegna a singhiozzo: fotogrammi a gruppi (41 ms, 82 ms, 82 ms
    per una da 15 al secondo) e, all'inizio di ogni gruppo di fotogrammi (2-4 s), il fotogramma-chiave arriva
    fino a 180 ms in ritardo trascinandosi dietro un pacchetto audio. Il filtro avanza di un passo e ogni volta
    corregge solo "gain" della differenza dall'arrivo: quei ritardi diventano pochi millisecondi invece di uno
    scatto, e audio e video, che hanno la stessa risposta, restano allineati. "floor" limita la correzione a un
    passo minimo e massimo.
    Quando il ritardo supera "limit" passi e il pacchetto dopo non arriva subito dietro (il fotogramma-chiave
    in ritardo si porta dietro quelli in coda) mancano dei pacchetti: il tempo salta di un numero intero di passi
    sulla stessa retta, non fino all'arrivo, che ha anche il suo ritardo.
    Senza "known" il passo è quello medio dall'inizio della registrazione fino al pacchetto precedente (durante
    la registrazione non si può sapere di più) e i primi "start" pacchetti passano come arrivano. Il ritardo del
    primo pacchetto e i buchi sotto il limite spostano la retta di 1/"gain" volte la loro parte sul passo medio,
    e la parte cala man mano che i pacchetti aumentano (con gain 0.05: una ventina di millisecondi per un buco
    di un secondo dopo un minuto di registrazione). Con "known" (passo vero, posizione del primo pacchetto e buchi
    veri, misurati sul file completo: vedi track_pacing) il ritmo è regolare dal primo pacchetto e il tempo salta
    solo dove mancano dei pacchetti.
    """
    if known:
        step, offset, jumps = known
        advance = f"({step:.9g}/TB)"
        if jumps:   # dopo un buco l'orologio salta: il pacchetto mancante non si riassegna a quelli dopo
            advance = f"({advance}+({_staircase(jumps, 'N')})/TB-({_staircase(jumps, '(N-1)')})/TB)"
        first, start = f"(STARTDTS+{offset:.9g}/TB)", 1
    else:
        # il passo medio fino al pacchetto precedente: un buco non lo gonfia appena arriva
        advance, first = "((PREV_INDTS-STARTDTS)/(N-1))", "DTS"
    gap = f"(DTS-PREV_OUTDTS-{advance})"
    correction = f"{gain}*{gap}" if known else f"clip({gain}*{gap},-{floor}*{advance},{floor}*{advance})"
    missing = f"gte({gap},{limit:g}*{advance})*gte(NEXT_DTS-DTS,{floor / 2:g}*{advance})"
    jump = f"{advance}*round((DTS-PREV_OUTDTS)/{advance})"
    dts = (f"if(lt(N,{start}),{first},if({missing},PREV_OUTDTS+{jump},"
           f"PREV_OUTDTS+{advance}+{correction}))")
    return f"setts=dts='{dts}':pts='PTS+({dts})-DTS'"


VIDEO_TIMING = regular_timing(gain=TIMING_GAIN, limit=TIMING_LIMIT, floor=TIMING_FLOOR)
AUDIO_TIMING = regular_timing(gain=TIMING_GAIN, limit=AUDIO_TIMING_LIMIT, floor=TIMING_FLOOR)


def track_pacing(moov: bytes, handler: bytes) -> tuple[float, float, list[tuple[int, float]]] | None:
    """Passo vero (secondi), posizione del primo pacchetto rispetto al suo arrivo e buchi veri, per una traccia.

    Il fotogramma-chiave e qualche pacchetto audio arrivano in ritardo (lo scatto lungo è seguito da uno o due
    corti) ma non spostano nulla: chi li segue torna al livello di prima. Un buco vero è uno stacco lungo dopo il
    quale i pacchetti restano più indietro di un numero intero di passi, e il tempo deve saltare di altrettanto.
    I buchi sono coppie (numero del pacchetto, tempo complessivo mancato in secondi).
    """
    for kind, codec, timescale, runs in _sample_timing(moov):
        if kind != handler:
            continue
        times, gaps, arrival = [], [], 0
        for count, delta in runs:
            if count > 0 and delta > 0 and len(times) < 200000:   # un indice danneggiato non deve bloccare il registratore
                count = min(count, 200000 - len(times))
                times.extend(range(arrival, arrival + count * delta, delta))
                gaps.extend([delta] * count)
                arrival += count * delta
        total = len(times)
        if total < 16:
            return None
        late = {i for i in range(1, total) if gaps[i - 1] > 1.5 * sorted(gaps)[total // 2]}
        if len(late) > total / 2:          # arrivi a gruppi così fitti che nessuno è "tipico": valgono tutti
            late = set()
        on_time = [i for i in range(total) if i not in late]
        if len(on_time) < 16:
            return None
        middle = sum(on_time) / len(on_time)
        spread = sum((i - middle) ** 2 for i in on_time)

        def middle_of(values: list[float]) -> float:
            return sorted(values)[len(values) // 2]

        # prima stima del passo: pendenza su finestre di quindici pacchetti in orario, presa la mediana. Un buco
        # allunga solo le finestre che lo contengono e non sposta la mediana
        reach = 15
        windows = sorted((times[i + reach] - times[i]) / reach for i in on_time
                         if i + reach < total and i + reach not in late)
        step, jumps = (windows[len(windows) // 2] if windows else 0.0), []
        if step < 0:
            return None
        for attempt in range(4):
            if attempt or not windows:
                # il passo vero è la pendenza della retta dei pacchetti in orario, tolto il tempo dei buchi: un buco
                # farebbe sembrare il passo più lungo. I buchi a loro volta si misurano su quella retta
                holes, shift, next_jump = [], 0.0, 0
                for i in range(total):
                    if next_jump < len(jumps) and i >= jumps[next_jump][0]:
                        shift = jumps[next_jump][1]
                        next_jump += 1
                    holes.append(shift)
                step = sum((i - middle) * (times[i] - holes[i] - times[on_time[0]]) for i in on_time) / spread
                if step <= 0:
                    return None
            if kind == b"soun" and codec == b"mp4a" and 0.8 * 1024 < step < 1.2 * 1024:
                step = 1024            # un pacchetto AAC dura sempre 1024 campioni: più esatto di qualunque misura
            # (qui i buchi non si tolgono: un pacchetto sta sempre più indietro di passi interi rispetto a prima)
            level = [t - i * step for i, t in enumerate(times)]
            # Un buco vero è uno stacco di almeno un passo e un quarto dopo il quale i pacchetti restano più indietro
            # di un numero intero di passi. Non conta un pacchetto isolato in ritardo (il fotogramma-chiave, con
            # quello in coda dietro): chi lo segue torna al livello di prima. Il confronto è con i pacchetti vicini,
            # perché il passo della prima stima non è esatto e il livello pende un poco
            jumps, shift, previous, line = [], 0.0, 0, None
            for i in range(1, total):
                if i < 3 or gaps[i - 1] < 1.25 * step:     # i primi pacchetti non bastano per un confronto
                    continue
                since = level[previous:i][-12:]
                # da dove si era rimasti: subito dopo un buco, con pochi pacchetti nuovi, vale il livello che la
                # retta deve avere (il buco è di passi interi), altrimenti la maggioranza dei pacchetti vicini
                base = middle_of(since) if line is None or len(since) >= 6 else line
                near = [x for x in level[i:i + 3] if x - base >= .5 * step]
                after = [x for x in level[i:i + 12] if x - base >= .5 * step]
                if total - i < 2 or len(near) < min(3, total - i) or len(after) < min(6, total - i):
                    continue                # ritardo isolato (o ultimo pacchetto: non si può sapere)
                missing = round((middle_of(near) - base) / step)
                if missing < 1:
                    continue
                shift += missing * step
                jumps.append((i, shift))
                previous, line = i, base + missing * step
        # la posizione dell'inizio è il livello dei pacchetti in orario fino al primo buco (il primo pacchetto può
        # essere il fotogramma-chiave, in ritardo): lo stesso per video e audio, così le due rette restano una
        # rispetto all'altra come al momento della ripresa
        start = [level[i] for i in on_time if not jumps or i < jumps[0][0]]
        return (step / timescale, middle_of(start) / timescale,
                [(i, value / timescale) for i, value in jumps])
    return None


def paced_filters(moov: bytes | None) -> list[str]:
    """Filtri per video e audio di un file già registrato, con ritmo, posizione d'inizio e buchi misurati sul file."""
    known = {handler: track_pacing(moov, handler) if moov else None for handler in (b"vide", b"soun")}
    if all(known.values()):
        # le due tracce partono dallo stesso istante: senza elenco di montaggio il contenitore MP4 non rappresenta
        # una traccia che inizia più tardi. La traccia che partirebbe dopo anticipa solo il primo pacchetto
        # (isolato: è arrivato insieme al fotogramma-chiave) e dal secondo va dritta sulla sua retta
        first = min(value[1] for value in known.values())
        known = {handler: (step, first, ([(1, offset - first)] if offset > first and not (jumps and jumps[0][0] <= 1) else [])
                           + [(index, offset - first + value) for index, value in jumps])
                 for handler, (step, offset, jumps) in known.items()}
    filters = []
    for handler, option, fallback in ((b"vide", "-bsf:v", VIDEO_TIMING), (b"soun", "-bsf:a", AUDIO_TIMING)):
        # sul file completo i buchi sono già misurati: la regola di sicurezza resta solo per un ritardo enorme
        filters += [option, regular_timing(gain=FILE_GAIN, limit=4, floor=TIMING_FLOOR, known=known[handler])
                    if known[handler] else fallback]
    return filters


def jittery_timeline(path: Path) -> bool:
    """File salvato con l'istante di arrivo: il passo tra un fotogramma e l'altro salta."""
    moov = _moov(path)
    if moov is None:
        return False
    for _handler, _codec, _timescale, runs in _sample_timing(moov):
        steps = sorted(delta for count, delta in runs if delta > 0 for _ in range(min(count, 10000)))
        if len(steps) < 30:
            continue
        typical = steps[len(steps) // 2]
        if typical and sum(1 for delta in steps if delta < typical * .6 or delta > typical * 1.4) > len(steps) * .1:
            return True
    return False


def arrival_clock_file(path: Path) -> bool:
    """Registrazione fatta con l'orologio di arrivo (dalla 0.2.12): i passi dei fotogrammi non sono quelli
    fissi dell'orologio RTSP della telecamera, né il salto delle registrazioni precedenti alla riparazione."""
    moov = _moov(path)
    if moov is None:
        return False
    for handler, _codec, timescale, runs in _sample_timing(moov):
        if handler != b"vide" or not runs:
            continue
        if runs[0][0] == 1 and runs[0][1] > 2 * timescale:
            return False
        steps = {delta for count, delta in runs}
        return len(steps) > 3 or max(steps) - min(steps) > 2
    return False


class Mp4Compatibility:
    def __init__(self, data: Path, ffmpeg: str, max_bytes: int = 256 * 1024 * 1024):
        self.directory = data / "apple_mp4"
        self.ffmpeg = ffmpeg
        self.max_bytes = max_bytes
        self.lock = asyncio.Lock()
        self.checked = {}

    async def compatible_path(self, source: Path) -> Path:
        """Repair broken audio timelines and HEVC tags without decoding the video."""
        try:
            stat = await asyncio.to_thread(source.stat)
            identity = f"v3:{source}:{stat.st_size}:{stat.st_mtime_ns}".encode()
            check = (identity, stat.st_dev, stat.st_ino, stat.st_ctime_ns)
            if check in self.checked:
                return source
            target = self.directory / (hashlib.sha256(identity).hexdigest() + ".mp4")
            if target.is_file():
                return target
            apple_tag = await asyncio.to_thread(needs_hvc1, source)
            bad_audio_edit = await asyncio.to_thread(needs_audio_edit_fix, source)
            timing = await asyncio.to_thread(broken_timeline, source)
            # registrato con l'istante di arrivo (dalla 0.2.12): tempi regolari senza scatti né buchi nell'audio
            jitter = not timing and await asyncio.to_thread(jittery_timeline, source)
            if not apple_tag and not bad_audio_edit and not timing and not jitter:
                if len(self.checked) >= 512:
                    self.checked.pop(next(iter(self.checked)))
                self.checked[check] = True
                return source
            async with self.lock:
                if target.is_file():
                    return target
                self.directory.mkdir(parents=True, exist_ok=True)
                temporary = target.with_suffix(".partial")
                try:
                    timing_args = []
                    if timing:
                        step, bad_audio = timing
                        timing_args += ["-bsf:v", f"setts=pts=N*{step}+PTS-DTS:dts=N*{step}:duration={step}"]
                        if bad_audio:
                            timing_args += ["-bsf:a", "setts=pts=N*1024:dts=N*1024:duration=1024"]
                    elif jitter:
                        # ritmo già misurato sul file completo: regolare dal primo fotogramma
                        moov = await asyncio.to_thread(_moov, source)
                        timing_args += paced_filters(moov)
                    process = await asyncio.create_subprocess_exec(
                        self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
                        "-ignore_editlist", "1", "-i", str(source), "-map", "0:v:0", "-map", "0:a?",
                        "-c", "copy", *timing_args, *(["-tag:v:0", "hvc1"] if apple_tag else []),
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
