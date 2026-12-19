"""One serial inference channel. Only the child loads ONNX."""
import asyncio
import json
import os
import sys
import time
from pathlib import Path


def serve():
    import numpy as np
    from ai import Detector, MODEL, cv2
    cv2.setNumThreads(1)
    model = Detector(MODEL)
    print(json.dumps(model.device), flush=True)
    stream = sys.stdin.buffer
    for line in iter(stream.readline, b""):
        op, arg = json.loads(line)
        frame = np.frombuffer(stream.read(640*360*3), np.uint8).reshape(360, 640, 3)
        result = model.infer(frame) if op == "infer" else getattr(model, op)(frame, arg)
        print(json.dumps(result, default=float), flush=True)


async def reap(proc):
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    # A full stdout pipe can prevent asyncio.Process.wait() from finishing.
    if proc.stdin:
        proc.stdin.close()
    if proc.stdout:
        while await proc.stdout.read(65536):
            pass
    await proc.wait()


class Engine:
    device = "ONNX"
    timeout = 15

    def __init__(self):
        self.proc = None
        self.busy = False
        self.last_ok = 0

    async def open(self):
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", __file__, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, limit=1024*1024)
        self.device = json.loads(await asyncio.wait_for(self.proc.stdout.readline(), 45))

    async def close(self):
        if self.proc:
            await reap(self.proc)
            self.proc = None

    async def call(self, op, frame, arg=None):
        assert not self.busy and frame.shape == (360, 640, 3) and frame.nbytes == 691200
        self.busy = True
        try:
            async with asyncio.timeout(self.timeout):
                self.proc.stdin.write(json.dumps([op, arg], default=float).encode() + b"\n")
                self.proc.stdin.write(frame.tobytes())
                await self.proc.stdin.drain()
                result = json.loads(await self.proc.stdout.readline())
                self.last_ok = time.monotonic()
                return result
        finally:
            self.busy = False


def metrics():
    result = {}
    for p in Path('/proc').glob('[0-9]*'):
        try:
            fields = (p/'stat').read_text().rsplit(')', 1)[1].split()
            for k, n in [('processes',1), ('zombies',int(fields[0]=='Z')),
                         ('threads',int(fields[17])), ('rss_mb',int(fields[21])*os.sysconf('SC_PAGE_SIZE')/1048576),
                         ('cpu_s',(int(fields[11])+int(fields[12]))/os.sysconf('SC_CLK_TCK'))]:
                result[k] = result.get(k, 0) + n
        except (OSError, ValueError, IndexError):
            continue
    for name in ('memory.events','cpu.stat','memory.current'):
        try:
            result[name] = (Path('/sys/fs/cgroup')/name).read_text().strip()[:300]
        except OSError:
            pass
    return result


def journal(path, data):
    try:
        if path.exists() and path.stat().st_size > 8*1024*1024:
            path.replace(path.with_suffix('.previous'))
        with path.open('a', encoding='utf8') as file:
            file.write(json.dumps(dict(metrics(), **data))+'\n')
    except OSError as exc:
        print("AI diagnostics", type(exc).__name__, flush=True)


if __name__ == "__main__":
    serve()
