"""A fix that needs the callers to change: it reads a new request header, an idempotency key or another value the
clients must start sending, and no file of the repository sends it. Measured in a replica, such a fix proves an API the
code does not have: it is not a correctness win of this code, at most a question for the owner."""

from __future__ import annotations

import os
import re
from pathlib import Path

# `Idempotency-Key header`, `an X-Request-Id request header`, `the header "Idempotency-Key"`
_NAMED = re.compile(r"[`'\"]?\b((?:X-[A-Za-z0-9-]+)|(?:[A-Z][a-z0-9]+(?:-[A-Z][a-z0-9]+)+))\b[`'\"]?\s+(?:request\s+)?header|"
                    r"\bheader\s+(?:named\s+|called\s+)?[`'\"]?\b([A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+)\b")
_KEY = re.compile(r"\bidempoten(?:cy|t)[-_ ]?(?:key|token|id)\b", re.I)
_CALLERS = re.compile(r"\b(?:clients?|callers?|the\s+(?:frontend|app|ui))\s+(?:must|should|would|need\s+to|have\s+to|to)\s+"
                      r"(?:send|pass|supply|provide|include|attach)\b", re.I)
_SKIP = {"node_modules", ".git", "vendor", "dist", "build", ".venv", "venv", "site-packages", "__pycache__", ".codecop", ".next"}
_TEXT = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rb", ".java", ".kt", ".rs", ".ex", ".exs", ".php", ".cs",
         ".swift", ".dart", ".vue", ".svelte"}


def _sent(root: Path, rx: re.Pattern) -> str:
    """The first code file:line that writes the value as a string (a header set, a field sent), or ''."""
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in _SKIP]
        for f in fn:
            if os.path.splitext(f)[1] not in _TEXT:
                continue
            p = Path(dp) / f
            try:
                if p.stat().st_size > 1_500_000:
                    continue
                for i, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
                    if rx.search(line):
                        return f"{p.relative_to(root)}:{i}"
            except OSError:
                continue
    return ""


def needs(fix: str, root) -> str:
    """What the fix needs the callers to start sending (words), or '' when it needs nothing new from them or a file of the
    repository already sends it."""
    text = str(fix or "")
    if not text.strip():
        return ""
    m = _NAMED.search(text)
    name = (m.group(1) or m.group(2)) if m else ""
    key = _KEY.search(text)
    if not (name or key or _CALLERS.search(text)):
        return ""
    if root is not None and Path(root).is_dir():
        if name and _sent(Path(root), re.compile(rf"[`'\"]{re.escape(name)}[`'\"]", re.I)):
            return ""
        if not name and key and _sent(Path(root), re.compile(r"[`'\"]idempoten(?:cy|t)[-_ ]?(?:key|token|id)[`'\"]", re.I)):
            return ""
    return f"the {name} header" if name else "an idempotency key" if key else "a value they do not send today"
