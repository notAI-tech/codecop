"""Is an evidence screenshot blank? A page that never rendered (a white or dark page, a spinner on an empty background)
shows nothing, so a problem whose only screenshots are blank is not shown (`ui.not_proven`), whatever the probe said.

Read on the host with the standard library only (zlib): an 8-bit PNG as Chromium writes it (grey, RGB, grey+alpha,
RGBA; not interlaced). Blank = the most common colour covers at least `share` of a sample of pixels and fewer than
`colours` distinct colours were seen (`[kinds.ui] blank_share`, `blank_colours`); a file that cannot be read is never
called blank.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

CHANNELS = {0: 1, 2: 3, 4: 2, 6: 4}       # PNG colour type -> channels (8-bit)
SHARE, COLOURS = 0.995, 16                # defaults: [kinds.ui] blank_share, blank_colours


def _rows(data: bytes):
    """(width, height, bpp, iterator of unfiltered rows) of an 8-bit non-interlaced PNG, else None."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, head = 8, [], None
    while pos + 8 <= len(data):
        n, typ = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        if typ == b"IHDR":
            head = struct.unpack(">IIBBBBB", body)
        elif typ == b"IDAT":
            idat.append(body)
        elif typ == b"IEND":
            break
        pos += 12 + n
    if not head or head[2] != 8 or head[3] not in CHANNELS or head[6] != 0:
        return None
    w, h, bpp = head[0], head[1], CHANNELS[head[3]]
    raw, stride = zlib.decompress(b"".join(idat)), w * CHANNELS[head[3]]

    def it():
        prev = bytearray(stride)
        for y in range(h):
            f, cur = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
            if f == 1:
                for i in range(bpp, stride):
                    cur[i] = (cur[i] + cur[i - bpp]) & 255
            elif f == 2:
                cur = bytearray((a + b) & 255 for a, b in zip(cur, prev))
            elif f == 3:
                for i in range(stride):
                    cur[i] = (cur[i] + ((cur[i - bpp] if i >= bpp else 0) + prev[i]) // 2) & 255
            elif f == 4:
                for i in range(stride):
                    a = cur[i - bpp] if i >= bpp else 0
                    b, c = prev[i], prev[i - bpp] if i >= bpp else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    cur[i] = (cur[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
            yield cur
            prev = cur
    return w, h, bpp, it()


def stats(path: Path, step: int = 4) -> dict | None:
    """{colours, top_share} over every `step`-th pixel of every `step`-th row (each row is still unfiltered), or None."""
    try:
        got = _rows(Path(path).read_bytes())
    except (OSError, zlib.error, struct.error, ValueError, IndexError):
        return None
    if not got:
        return None
    w, h, bpp, rows = got
    seen: dict[bytes, int] = {}
    try:
        for y, row in enumerate(rows):
            if y % step:
                continue
            for x in range(0, w, step):
                px = bytes(row[x * bpp:x * bpp + min(bpp, 3)])
                seen[px] = seen.get(px, 0) + 1
    except (zlib.error, IndexError, ValueError):
        return None
    total = sum(seen.values())
    return {"colours": len(seen), "top_share": round(max(seen.values()) / total, 4)} if total else None


def is_blank(path: Path, share: float = SHARE, colours: int = COLOURS) -> dict | None:
    """The stats when the image is blank or near-uniform, else None (also None when it cannot be read)."""
    s = stats(path)
    return s if s and s["top_share"] >= share and s["colours"] < colours else None
