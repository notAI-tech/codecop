"""Local proof intake. No execution or interpretation of reported outcomes."""
import os
import re
import struct
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from dataclasses import replace
from .contracts import Blob
from .scope import LIMIT, _git, _read

# Keep the provider shapes from proofs/rules. A naked digest is common in
# transcripts, so require a credential name for otherwise opaque values.
_SECRET = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY|"
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bsk-[A-Za-z0-9_-]{16,}|"
    r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}|\bxox[abprs]-[A-Za-z0-9-]{10,}|"
    r"\bAIza[0-9A-Za-z_-]{30,}|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|"
    r"(?i:://[^\s/:@]*:(?!(?:changethis|password)@)[^\s/@]{8,}@)|"
    r"(?i:(?:\bbearer\s+|\bmysql\b[^\n]*?\s-p)(?!changethis\b|password\b)\S{8,}|"
    r"""\b[\w.-]{0,80}(?:password|passwd|passphrase|pwd|secret|token|authorization|"""
    r"""(?:api|access|private|signing)[_ -]?key|credentials?)["']?\s*[:=]\s*["']?(?!changethis\b|password\b)[^\s"',}\]]{8,}|"""
    r"""\b[\w.-]{0,80}key["']?\s*[:=]\s*["']?[a-z0-9+/_=-]{16,})"""
)
MASK = "[possible credential removed]"


def check_text(text: str, field="proof"):
    if hit := _SECRET.search(text):
        line = text.count("\n", 0, hit.start()) + 1
        raise ValueError(f"Remove the possible credential in {field} on line {line} and resubmit.")


def mask(text):
    """The text with each possible credential replaced, and the line of the first (0: none)."""
    if not (hit := _SECRET.search(text)):
        return text, 0
    return _SECRET.sub(MASK, text), text.count("\n", 0, hit.start()) + 1


def _jpeg_size(data):
    pos = 2
    while pos + 9 <= len(data) and data[pos] == 255:
        if data[pos + 1] == 255:
            pos += 1
            continue
        marker, size = struct.unpack_from(">BH", data, pos + 1)
        if size < 2 or pos + size + 2 > len(data):
            break
        if marker in (0xc0, 0xc1, 0xc2) and size >= 8:
            height, width = struct.unpack_from(">HH", data, pos + 5)
            return width, height
        pos += 2 + size
    return None, None


def _webp_size(data):
    kind = data[12:16]
    if kind == b"VP8X" and len(data) >= 30:
        return tuple(1 + int.from_bytes(data[i:i+3], "little") for i in (24, 27))
    if kind == b"VP8L" and len(data) >= 25 and data[20] == 47:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 16383) + 1, ((bits >> 14) & 16383) + 1
    if kind == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        return tuple(n & 16383 for n in struct.unpack_from("<HH", data, 26))
    return None, None


def _describe(data):
    digest = sha256(data).hexdigest()
    if data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") and len(data) >= 33:
        mime = "image/png"
        width, height = struct.unpack_from(">II", data, 16)
    elif data.startswith(b"\xff\xd8"):
        mime = "image/jpeg"
        width, height = _jpeg_size(data)
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
        width, height = _webp_size(data)
    elif data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 13:
        mime = "image/gif"
        width, height = struct.unpack_from("<HH", data, 6)
    else:
        mime, width, height = "text/plain", None, None
    return Blob(digest, mime, len(data), width, height)


def _capture(rt, scope, path, *, screenshot=False):
    """Resolve relative proof against the checkout and keep its bytes locally, a text's possible credentials masked.
    A tracked file is only referenced: none of its bytes are stored or sent. Returns the blob and the first masked line."""
    path = rt.root / path
    resolved = path.resolve()
    for candidate in (path, resolved):
        if any(re.match(r"(?i)\.env|id_(rsa|ed25519|ecdsa|dsa)|.*(?:private_key|\.(pem|key|p12|pfx|jks)$)", part)
               for part in candidate.parts):
            raise ValueError("Private proof filename.")
    path = resolved
    tracked = ""
    # An explicitly submitted screenshot needs its own approved bytes for the viewer.
    if not screenshot and path.is_relative_to(rt.root):
        rel = path.relative_to(rt.root).as_posix()
        if scope.mode == "committed":
            found = _git(rt.root, "ls-tree", "-z", scope.head, "--", rel)
        else:
            found = _git(rt.root, "ls-files", "-z", "--", rel)
        if found:
            tracked = rel
    data = _read(path.anchor, path.relative_to(path.anchor).as_posix())[1]
    if len(data) > LIMIT:
        raise ValueError("Proof exceeds 2 MiB. Hand in only the relevant part.")
    check_text(path.name, "filename")
    line = 0
    if not tracked and _describe(data).mime == "text/plain":
        text, line = mask(data.decode("utf-8", "replace"))
        data = text.encode() if line else data
    blob = replace(_describe(data), name=path.name, tracked=tracked)
    if not tracked:
        # Publish only complete local files, including on concurrent retries.
        with NamedTemporaryFile(dir=rt.blobs, delete=False) as tmp:
            try:
                tmp.write(data)
                tmp.close()
                os.replace(tmp.name, rt.blobs / blob.sha256)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    return blob, line
