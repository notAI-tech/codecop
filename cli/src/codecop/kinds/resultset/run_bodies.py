"""CodeCop's child for bodies held in memory (bodies.py): one JSON request on stdin, one JSON line on stdout, one mode of
one size per process. A generated body of `bytes` bytes sits in a spooled temporary file (as a framework holds an upload)
and is copied to the sink the way the code does (`whole`: one read of everything, then one write) or in chunks
(`stream`). Measured: the peak memory of this process during the copy (tracemalloc) and the time; the bytes the sink
received are hashed afterwards. No string of the repository is used."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import time
import tracemalloc

BLOCK = 1 << 20


def make_source(n: int):
    f = tempfile.SpooledTemporaryFile(max_size=BLOCK)
    seed = hashlib.sha256(b"codecop").digest() * (BLOCK // 32)
    left, i = n, 0
    while left > 0:
        part = (seed[i % 251:] + seed[:i % 251])[:left]
        f.write(part)
        left -= len(part)
        i += 1
    f.seek(0)
    return f


class Upload:
    """The async face of an upload: read(size) off the loop, like a framework's upload object."""

    def __init__(self, f):
        self.file = f

    async def read(self, size: int = -1):
        return await asyncio.to_thread(self.file.read, size)


async def whole(up, sink):
    content = await up.read()
    await asyncio.to_thread(sink.write, content)


async def stream(up, sink, chunk):
    while True:
        part = await up.read(chunk)
        if not part:
            break
        await asyncio.to_thread(sink.write, part)


def main():
    req = json.loads(sys.stdin.read() or "{}")
    n, mode, chunk = int(req["bytes"]), req["mode"], int(req.get("chunk") or BLOCK)
    up = Upload(make_source(n))
    fd, path = tempfile.mkstemp(prefix="codecop-body-")
    try:
        with os.fdopen(fd, "wb") as sink:
            tracemalloc.start()
            t = time.perf_counter()
            asyncio.run(whole(up, sink) if mode == "whole" else stream(up, sink, chunk))
            ms = (time.perf_counter() - t) * 1000
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
        h, got = hashlib.sha256(), 0
        with open(path, "rb") as fh:
            while True:
                b = fh.read(BLOCK)
                if not b:
                    break
                h.update(b)
                got += len(b)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    print(json.dumps({"mode": mode, "bytes": n, "peak_bytes": int(peak), "ms": round(ms, 2), "out_bytes": got, "hash": h.hexdigest()}))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:      # noqa: BLE001
        print(json.dumps({"error": f"{type(e).__name__}: {e}"[:200]}))
