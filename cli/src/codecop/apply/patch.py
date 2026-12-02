"""A query rewrite as a unified diff against the repository file. The repository is only read; the diff goes to the out dir.

A diff is written only when every link is exact:

  1. the benchmarked baseline is the code's SQL with nothing changed but its parameters (so the rewrite, which was
     written against the baseline, can be carried back to the code's own placeholder style);
  2. the code's SQL is found as one literal: in the call site's file, or in exactly one other file of that language;
  3. the new text fits inside that literal without escaping.

Otherwise the plan says which link broke and carries the rewritten SQL as text. Nothing is guessed.
"""

from __future__ import annotations

import difflib
import os
import re
from pathlib import Path

from .. import formerly

PARAM = re.compile(r"\{(\w+):[^{}]+\}")
POSITIONAL = ("?", "%s")
SKIP_DIRS = {".git", "node_modules", "target", "vendor", "build", "dist", ".venv", "venv", "__pycache__", ".codecop", formerly.OLD_OUT_DIR, ".idea", ".gradle", ".codecop-learnings"}
MAX_FILE_BYTES = 2_000_000
MAX_FILES = 8000


def _flex(text: str) -> str:
    """A regex for `text` that accepts any run of whitespace where `text` has one (and none at its ends)."""
    return r"\s+".join(re.escape(t) for t in text.split())


def placeholder_map(baseline: str, original: str) -> tuple[dict[str, str], list[str]] | None:
    """What each `{name:Type}` of the benchmarked SQL stands for in the code's SQL, and the names in order.

    None when the two differ in anything but those parameters."""
    names = PARAM.findall(baseline)
    pieces = PARAM.split(baseline)[::2]          # the text between the parameters
    pattern = r"\s*"
    for i, piece in enumerate(pieces):
        tokens = piece.split()
        lead = r"\s*" if piece[:1].isspace() else ""
        trail = r"\s*" if piece[-1:].isspace() else ""
        pattern += lead + r"\s+".join(re.escape(t) for t in tokens) + trail
        if i < len(names):
            pattern += r"(%\(\w+\)s|[^\s,()]{1,80}|'[^'\n]{0,200}')"
    m = re.fullmatch(pattern + r"\s*;?\s*", original, re.S)
    if not m:
        return None
    mapping: dict[str, str] = {}
    for name, text in zip(names, m.groups()):
        if mapping.setdefault(name, text) != text and text not in POSITIONAL:
            return None            # one parameter, two different spellings in the code: not a plain substitution
    return mapping, names


def to_code_sql(new_sql: str, mapping: dict[str, str]) -> tuple[str, list[str]] | tuple[None, str]:
    """The rewrite in the code's placeholder style, with the parameter names in the order they now appear."""
    order = PARAM.findall(new_sql)
    missing = sorted({n for n in order if n not in mapping})
    if missing:
        return None, f"the rewrite uses a parameter the code does not bind: {', '.join(missing)}"
    return PARAM.sub(lambda m: mapping[m.group(1)], new_sql), order


def _candidates(root: Path, site_file: str, anchor: str) -> list[Path]:
    """The call site's file first, then other files of the same language that contain the anchor text."""
    first = root / site_file
    out = [first] if first.is_file() else []
    suffix = first.suffix
    if not suffix or not anchor:
        return out
    seen = 0
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for name in files:
            if not name.endswith(suffix):
                continue
            path = Path(base) / name
            seen += 1
            if seen > MAX_FILES:
                return out
            if path == first:
                continue
            try:
                if path.stat().st_size <= MAX_FILE_BYTES and anchor in path.read_text(errors="replace"):
                    out.append(path)
            except OSError:
                continue
    return out


def _delimiter(text: str, start: int, suffix: str) -> tuple[str, tuple[str, ...]]:
    """Which kind of literal the SQL sits in, and which characters cannot be added to it as they are."""
    before = text[:start].rstrip()
    if suffix == ".sql":
        return "a .sql file", ()
    if before.endswith('"""'):
        return 'a """ text block', ('"""', "\\")
    if before.endswith("'''"):
        return "a ''' string", ("'''", "\\")
    if before.endswith("`"):
        return "a raw string", ("`",)
    if before.endswith('"'):
        return "a string literal", ('"', "\\", "\n")
    if before.endswith("'"):
        return "a string literal", ("'", "\\", "\n")
    return "a literal that starts before the SQL", ('"', "`", "\\")


def _edit(text: str, start: int, end: int, new_sql: str) -> tuple[str, list[str]]:
    """Replace the SQL in text[start:end] by `new_sql`, touching only the tokens that differ so the file keeps its layout."""
    old = [(m.group(0), start + m.start(), start + m.end()) for m in re.finditer(r"\S+", text[start:end])]
    new = new_sql.split()
    ops = difflib.SequenceMatcher(a=[t for t, _, _ in old], b=new, autojunk=False).get_opcodes()
    out, inserted, cursor = [], [], start
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            continue
        piece = " ".join(new[j1:j2])
        if tag == "insert":
            at = old[i1][1] if i1 < len(old) else old[-1][2]
            out.append(text[cursor:at] + (piece + " " if i1 < len(old) else " " + piece))
            cursor = at
        elif tag == "delete":
            a = old[i1 - 1][2] if i1 > 0 else old[i1][1]            # take the whitespace before the removed tokens with them
            b = old[i2 - 1][2] if i1 > 0 else (old[i2][1] if i2 < len(old) else old[i2 - 1][2])
            out.append(text[cursor:a])
            cursor = b
        else:
            out.append(text[cursor:old[i1][1]] + piece)
            cursor = old[i2 - 1][2]
        if piece:
            inserted.append(piece)
    return text[:start] + "".join(out) + text[cursor:], inserted


def _unified(old: str, new: str, rel: str) -> str:
    lines = []
    for line in difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True), fromfile=f"a/{rel}", tofile=f"b/{rel}", n=3):
        lines.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(lines)


def build(root: Path | None, finding: dict, variant: dict) -> dict:
    """The patch for one rewrite, or why there is none. `root`: the repository, read-only."""
    site = finding["site"]
    out = {"status": "not_located", "reason": "", "site": {"file": site["file"], "line": site["line"]}, "file": "", "line": 0, "diff": "",
           "new_sql": "", "bind_order": [], "literal": ""}
    original, baseline, new = finding.get("original_sql") or "", finding["baseline_sql"], variant.get("sql") or ""
    if "«" in original or site.get("resolution") == "template":
        out["reason"] = "the query is assembled from pieces at run time: there is no single literal to change"
        out["new_sql"] = new
        return out
    mapped = placeholder_map(baseline, original)
    if mapped is None:
        out["reason"] = "the benchmarked query differs from the code's SQL in more than its parameters"
        out["new_sql"] = new
        return out
    mapping, old_order = mapped
    code_sql, new_order = to_code_sql(new, mapping)
    if code_sql is None:
        out["reason"], out["new_sql"] = new_order, new
        return out
    out["new_sql"] = code_sql
    positional = any(v in POSITIONAL for v in mapping.values())
    if root is None or not Path(root).is_dir():
        out["reason"] = "the repository is not on this machine"
        return out
    root = Path(root)
    tokens = original.split()
    anchor = max(tokens[:40], key=len, default="") if tokens else ""
    pattern = re.compile(_flex(original.rstrip().rstrip(";")))
    hits = []
    for path in _candidates(root, site["file"], anchor if len(anchor) >= 8 else ""):
        try:
            text = path.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        found = [(path, text, m.start(), m.end()) for m in pattern.finditer(text)]
        if found and path == root / site["file"]:
            # the call site's own file: the occurrence nearest the call wins
            hits = [min(found, key=lambda h: abs(h[1].count("\n", 0, h[2]) + 1 - site["line"]))]
            break
        hits += found
    if not hits:
        out["reason"] = "the SQL was not found as one literal (it may be concatenated, escaped or formatted in the source)"
        return out
    if len(hits) > 1:
        out["reason"] = f"the same SQL appears {len(hits)} times outside the call site's file: which one the call uses is not certain"
        return out
    path, text, start, end = hits[0]
    rel = path.relative_to(root).as_posix()
    kind, forbidden = _delimiter(text, start, path.suffix)
    new_text, inserted = _edit(text, start, end, code_sql.rstrip().rstrip(";"))
    bad = next((c for c in forbidden for piece in inserted if c in piece), None)
    if bad is not None:
        out["reason"] = f"the new SQL has a character ({bad!r}) that must be escaped inside {kind}"
        return out
    if any("%" in v for v in mapping.values()) and any("%" in re.sub(r"%\(\w+\)s|%s", "", piece) for piece in inserted):
        out["reason"] = "the SQL is a % format string and the new text adds a % sign"
        return out
    if new_text == text:
        out["reason"] = "the rewrite is the same text as the code's SQL"
        return out
    out.update(file=rel, line=text.count("\n", 0, start) + 1, diff=_unified(text, new_text, rel), literal=kind)
    if positional and new_order != old_order:
        out.update(status="needs_argument_change", bind_order=new_order,
                   reason="the placeholders are positional and their order changes: the bound arguments must follow")
    else:
        out.update(status="exact", reason="")
    return out
