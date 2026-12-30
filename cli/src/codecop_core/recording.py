"""Optional conversion of a short local Playwright recording for a pull request."""
from datetime import datetime
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from . import evidence, scope
from .scope import LIMIT


def convert(source: Path, destination: Path) -> None:
    """Save a looping GIF in a new file. Reject oversize clips rather than publish part of the interaction."""
    if source.suffix.lower() != ".webm" or source.is_symlink() or not source.is_file():
        raise ValueError("Use a local Playwright .webm recording.")
    # Force a single container on stdin. Neither filenames nor playlist references are URLs for FFmpeg to open.
    filters = ("fps=10,scale='min(800,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:flags=lanczos,"
               "split[a][b];[a]palettegen[p];[b][p]paletteuse=dither=bayer:diff_mode=rectangle")
    try:
        with source.open("rb") as video:
            result = subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-progress", "pipe:2",
                 "-protocol_whitelist", "pipe", "-f", "webm", "-max_pixels", "8847360", "-t", "16", "-i", "pipe:0",
                 "-map", "0:v:0", "-an", "-vf", filters, "-fs", str(LIMIT + 1), "-loop", "0", "-f", "gif", "pipe:1"],
                stdin=video, capture_output=True, timeout=30, check=True)
    except FileNotFoundError as exc:
        raise ValueError("FFmpeg or the recording is missing. Use screenshots instead.") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("FFmpeg could not convert the recording. Use screenshots instead.") from exc
    gif = result.stdout
    frames = re.findall(rb"^frame=\s*(\d+)", result.stderr, re.M)
    if len(gif) > LIMIT or frames and int(frames[-1]) > 150:
        raise ValueError("Use a recording up to 15 seconds that converts to a GIF under 2 MiB.")
    if not frames or int(frames[-1]) < 2 or not gif.startswith(b"GIF89a") or not gif.endswith(b";"):
        raise ValueError("No usable animation in the recording.")
    try:
        with destination.open("xb") as out:
            out.write(gif)
    except OSError as exc:
        raise ValueError("Choose a new, writable GIF destination.") from exc


def _animation(data):
    """Walk gifenc's looping full-frame blocks, skipping palettes and compressed image bytes."""
    def palette(flags):
        return 3 * (2 << (flags & 7)) if flags & 128 else 0

    loop = b"\x21\xff\x0bNETSCAPE2.0\x03\x01\0\0\0"
    pos = 13 + palette(data[10])
    if not data.startswith(loop, pos):
        return False
    pos += len(loop)
    frames = duration = 0
    while data.startswith(b"\x21\xf9\x04\0", pos):
        delay = int.from_bytes(data[pos+4:pos+6], "little")
        duration += delay
        frames += 1
        if not delay or duration > 1500 or frames > 150 or pos + 19 >= len(data):
            return False
        if data[pos+6:pos+17] != b"\0\0,\0\0\0\0" + data[6:10]:
            return False
        pos += 18 + palette(data[pos+17])
        if not data.startswith(b"\x08", pos) or pos + 1 >= len(data) or not data[pos+1]:
            return False
        pos += 1
        while pos < len(data) and data[pos]:
            pos += data[pos] + 1
        pos += 1
    return frames >= 2 and data[pos:] == b";"


def prepare(rt, snapshot, info, demo):
    """Bind a reviewed recording to this round. Only the converted image goes into the local blob store."""
    if not isinstance(demo, dict) or demo.get("reviewed") is not True:
        raise ValueError("inspect the whole recording for private data first, then set reviewed to true")
    path = Path(demo.get("path", ""))
    caption = demo.get("shows")
    if path.parent != Path("proofs") or not scope._safe(str(path)):
        raise ValueError("use proofs/name.gif or proofs/name.webm")
    if not isinstance(caption, str) or not caption.strip() or len(caption) > 140:
        raise ValueError("include a short caption in shows (up to 140 characters)")
    folder = Path(info["folder"])
    source = folder / path
    if source.resolve().parent != folder.resolve() / "proofs" or source.is_symlink():
        raise ValueError("use a local recording from this review")
    if source.stat().st_mtime < datetime.fromisoformat(info["started"]).timestamp():
        raise ValueError("recording predates the review")
    if source.suffix.lower() == ".gif":
        blob, _ = evidence._capture(rt, snapshot, source, screenshot=True)
        if (blob.mime != "image/gif" or not 0 < (blob.width or 0) <= 800 or not 0 < (blob.height or 0) <= 720
                or not _animation((rt.blobs / blob.sha256).read_bytes())):
            raise ValueError("use a looping GIF from the demo helper, up to 15 seconds")
        return caption.strip(), blob
    with TemporaryDirectory() as tmp:
        gif = Path(tmp) / "demo.gif"
        convert(source, gif)
        blob, _ = evidence._capture(rt, snapshot, gif, screenshot=True)
    if blob.mime != "image/gif" or not blob.width or not blob.height:
        raise ValueError("unreadable GIF")
    return caption.strip(), blob
