"""Advisory "Could be smaller" hints on a change (while building in `what_to_prove`, one line on the pull request).

  same     a NEW function at least SAME (80%) the same as an existing one, or as another new one: "this new function is
           84% the same as `x` at path:line: call or extend it; about N lines"
  unread   a NEW export nothing reads: no caller and its name nowhere else in the repository (git grep, every tracked and
           untracked file, templates and configs included)

  refactor   a repeated block or substantial growth in a long function or file (refactor.py)

Never Required, never blocking, never a row: at most MAX together, no answer needed. When the agent removes the code or
reuses the other function, the hint is gone on the next call. A new function is one whose lines the change added for
the most part (70%). "The same" is the share of the new function's 6-token shingles found in the other one; a pair
that is a copy on purpose (a header saying byte-identical, kept in sync, vendored) is never hinted.

What exists is read from the call graph a scan or an earlier call wrote (callgraph.json), kept per commit in
CodeCop's state directory for the repository and built once when there is none (seconds; nothing of the repository
runs); the changed files themselves are parsed again on every call.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path

from ... import callgraph as CG

MAX = 5
SAME = 0.8
BIGGER = 2                  # the other function at most twice the new one's size (shingles)
NEW_SHARE = 0.7
MIN_LINES = 6
MIN_TOKENS = 50
CACHE_DAYS = 7
KEEP_NAMES = {"main", "default", "render", "new", "fmt", "from", "into", "handler", "setup", "teardown", "constructor", "run", "call",
              "handle", "middleware", "loader", "action", "meta", "GET", "POST", "PUT", "DELETE", "PATCH"}


def _git(root: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _is_ancestor(root: Path, commit: str) -> bool:
    if not commit:
        return False
    try:
        return subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", commit, "HEAD"], capture_output=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def existing_graph(root: Path, out: Path | None = None) -> dict | None:
    """A call graph of this repository whose commit HEAD contains: the out dir's (a scan's), else the state dir's (an
    earlier call's); built and kept in the state dir when neither is recent enough."""
    from ... import statedir
    cache = statedir.repo_dir(root) / "callgraph"
    for d in ([Path(out)] if out else []) + [statedir.out_dir(root, migrate=False), cache]:
        doc = CG.load(d)
        if doc and _is_ancestor(root, doc.get("commit") or "") and time.time() - _age(d) < CACHE_DAYS * 86400:
            return doc
    try:
        g = CG.build(root)
        CG.write(g, cache)
        return g.doc
    except Exception:       # noqa: BLE001 -- no graph: the hints say nothing
        return None


def _age(d: Path) -> float:
    try:
        return (Path(d) / CG.FILE).stat().st_mtime
    except OSError:
        return 0.0


def _new_ranges(files: list[dict]) -> dict[str, set[int]]:
    out = {}
    for f in files:
        if f.get("status") == "deleted" or f.get("binary"):
            continue
        s = set()
        for a, b in f.get("lines") or []:
            s.update(range(int(a), int(b) + 1))
        if s:
            out[f["path"]] = s
    return out


def _parse(root: Path, rels: list[str]):
    from ...discover import LANG_BY_EXT
    from ...discover import origins
    by_lang: dict[str, list[str]] = {}
    for rel in rels:
        lang = LANG_BY_EXT.get(os.path.splitext(rel)[1])
        if lang in origins.LANGS:
            by_lang.setdefault(lang, []).append(rel)
    if not by_lang:
        return [], {}
    ix, _l, entries, callers = origins.build(root, by_lang, origins.load_entry_rules())
    return ix.fns, {"entries": {t.id for e in entries for t in e.targets}, "callers": callers, "framework": {c for c, _ in ix.framework_edges}}


def _declared(text_head: str) -> bool:
    from .finders import COPYNOTE
    return bool(COPYNOTE.search(text_head[:3000]))


def _test_case(path: str, name: str) -> bool:
    # Test inputs often differ only in literals, which whole-function matching masks.
    # Keep looking for duplicate helpers, but don't suggest calling one test from another.
    from .finders import TESTP
    return bool(TESTP.search(path) and re.match(r"(?:[Tt]est(?:_|[A-Z])|[Ff]uzz[A-Z]|[Bb]enchmark[A-Z])", name))


def hints(root: Path, ch: dict, out: Path | None = None, max_hints: int = MAX) -> dict:
    """{hints: [{kind, where, file, line, end, name, what, do, lines}], lines (about how many the change could lose),
    looked (new functions read), seconds}. Never raises."""
    t0 = time.monotonic()
    root = Path(root).resolve()
    try:
        return _hints(root, ch, out, max_hints, t0)
    except Exception as e:      # noqa: BLE001 -- a hint never stops the list
        return {"hints": [], "lines": 0, "looked": 0, "seconds": round(time.monotonic() - t0, 1), "error": f"{type(e).__name__}: {str(e)[:160]}"}


def _hints(root: Path, ch: dict, out: Path | None, max_hints: int, t0: float) -> dict:
    from . import refactor
    from .finders import GEN, TESTP, _decorated
    added = {f: s for f, s in _new_ranges(ch.get("files") or []).items() if not GEN.search(f)}
    added = {f: s for f, s in added.items() if (root / f).is_file() and not CG.set_aside_reason(root, f, _read(root, f, 4000))}
    if not added:
        return {"hints": [], "lines": 0, "looked": 0, "seconds": round(time.monotonic() - t0, 1)}
    fns, facts = _parse(root, sorted(added))
    lines = {f: _read(root, f).split("\n") for f in added}
    new, old_here = [], []
    for fn in fns:
        if fn.module or fn.inline or fn.file not in added:
            continue
        n = fn.end - fn.start + 1
        if sum(1 for i in range(fn.start, fn.end + 1) if i in added[fn.file]) >= NEW_SHARE * n:
            new.append(fn)
        else:
            old_here.append(fn)
    found = []
    sh_new = {}
    for fn in new:
        if fn.end - fn.start + 1 < MIN_LINES or _test_case(fn.file, fn.name):
            continue
        toks = CG.tokens(fn.file, lines[fn.file], fn.start, fn.end)
        if len(toks) >= MIN_TOKENS:
            sh_new[fn.id] = CG.shingles(toks)
    if sh_new:
        found += _same(root, new, old_here, sh_new, lines, out)
    found += _unread(root, [fn for fn in new if not TESTP.search(fn.file)], facts, lines, _decorated)
    found += refactor.hints(root, ch, fns, lines, added, found)
    found.sort(key=lambda h: -h["lines"])
    seen, kept = set(), []
    for h in found:
        if (h["file"], h["line"]) in seen:
            continue
        seen.add((h["file"], h["line"]))
        kept.append(h)
    kept = kept[:max_hints]
    return {"hints": kept, "lines": sum(h["lines"] for h in kept), "looked": len(new), "seconds": round(time.monotonic() - t0, 1)}


def _read(root: Path, rel: str, n: int = 0) -> str:
    try:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[:n] if n else text


def _cover(a: set, b: set) -> float:
    return len(a & b) / len(a) if a else 0.0


def _same(root: Path, new: list, old_here: list, sh_new: dict, lines: dict, out: Path | None) -> list[dict]:
    from .finders import _bands
    hints = []
    changed = set(lines)
    # what exists: the graph's functions of the files this change leaves alone, and the changed files' functions it kept
    doc = existing_graph(root, out) or {"files": [], "functions": []}
    bands = defaultdict(list)
    cands: dict = {}
    for f in doc["functions"]:
        rel = doc["files"][f["file"]] if f["file"] < len(doc["files"]) else ""
        if not f.get("fp") or rel in changed or _test_case(rel, f["name"]):
            continue
        key = ("g", f["id"])
        cands[key] = (rel, f["name"], f["lines"][0], f["lines"][1])
        for b in _bands(f["fp"]):
            bands[b].append(key)
    for fn in old_here:
        if fn.end - fn.start + 1 < MIN_LINES or _test_case(fn.file, fn.name):
            continue
        toks = CG.tokens(fn.file, lines[fn.file], fn.start, fn.end)
        if len(toks) < MIN_TOKENS:
            continue
        key = ("h", fn.id)
        cands[key] = (fn.file, fn.name, fn.start, fn.end)
        for b in _bands(CG.fingerprint(CG.signature(CG.shingles(toks)))):
            bands[b].append(key)
    texts: dict[str, list[str]] = dict(lines)
    heads = {}

    def head(rel):
        if rel not in heads:
            heads[rel] = "\n".join(texts_of(rel)[:60])
        return heads[rel]

    def texts_of(rel):
        if rel not in texts:
            texts[rel] = _read(root, rel).split("\n")
        return texts[rel]
    new_by = {fn.id: fn for fn in new}
    for fid, s in sh_new.items():
        fn = new_by[fid]
        if _declared(head(fn.file)):
            continue
        sig = CG.fingerprint(CG.signature(s))
        seen = Counter()
        for b in _bands(sig):
            for key in bands.get(b, ()):
                seen[key] += 1
        best = None
        for key, _n in seen.most_common(20):
            rel, name, a, z = cands[key]
            if rel == fn.file and a <= fn.start <= z or _declared(head(rel)):
                continue
            ts = CG.tokens(rel, texts_of(rel), a, z)
            if len(ts) < 20:
                continue
            other = CG.shingles(ts)
            if len(other) > BIGGER * len(s):
                continue        # a function that holds a copy among much else (a page holding its handlers) is not one to call
            c = _cover(s, other)
            if c >= SAME and (best is None or c > best[0]):
                best = (c, rel, name, a)
        if best:
            c, rel, name, a = best
            n = fn.end - fn.start + 1
            hints.append({"kind": "same", "file": fn.file, "line": fn.start, "end": fn.end, "name": fn.name, "pct": round(c * 100),
                          "other": {"file": rel, "line": a, "name": name}, "lines": max(1, round(n * c)),
                          "what": f"this new function `{fn.name}` is {round(c * 100)}% the same as `{name}` at {rel}:{a}",
                          "do": "call or extend it"})
    ids = sorted(sh_new)
    for i in range(len(ids)):
        for k in range(i + 1, len(ids)):
            a, b = new_by[ids[i]], new_by[ids[k]]
            if a.file == b.file and (a.start <= b.start <= a.end or b.start <= a.start <= b.end):
                continue
            if _declared(head(a.file)) or _declared(head(b.file)):
                continue
            sa, sb = sh_new[a.id], sh_new[b.id]
            if max(len(sa), len(sb)) > BIGGER * min(len(sa), len(sb)):
                continue
            c = max(_cover(sa, sb), _cover(sb, sa))
            if c >= SAME:
                small, big = (a, b) if a.end - a.start <= b.end - b.start else (b, a)
                n = small.end - small.start + 1
                hints.append({"kind": "same", "file": small.file, "line": small.start, "end": small.end, "name": small.name,
                              "pct": round(c * 100), "other": {"file": big.file, "line": big.start, "name": big.name, "new": True},
                              "lines": max(1, round(n * c)),
                              "what": f"this new function `{small.name}` is {round(c * 100)}% the same as the new `{big.name}` at {big.file}:{big.start}",
                              "do": "keep one, with a parameter for what differs"})
    return hints


def _unread(root: Path, new: list, facts: dict, lines: dict, decorated) -> list[dict]:
    """A new exported function nothing reads: no caller among the changed files, and its name nowhere else."""
    out = []
    for fn in new:
        ls = lines[fn.file]
        h = ls[fn.start - 1] if 0 < fn.start <= len(ls) else ""
        if not CG._exported(fn, h) or fn.test or fn.abstract or fn.id in facts["entries"] or fn.id in facts["framework"]:
            continue
        if len(fn.name) < 3 or fn.name in KEEP_NAMES or fn.name.startswith(("__", "test")) or fn.method:
            continue
        if any(c != fn.id for c in facts["callers"].get(fn.id, ())) or decorated(ls, fn.start, h):
            continue
        if re.match(r"(visit_|handle_|do_|on_|use[A-Z])", fn.name) or re.match(r"^\s*['\"\w$.-]+\s*:", h):
            continue
        if _mentions(root, fn.name) > 1:
            continue
        n = fn.end - fn.start + 1
        out.append({"kind": "unread", "file": fn.file, "line": fn.start, "end": fn.end, "name": fn.name, "lines": n,
                    "what": f"the new export `{fn.name}` is read nowhere: no caller, and its name appears nowhere else",
                    "do": "drop it, or use it"})
    return out


def _mentions(root: Path, name: str) -> int:
    """Lines naming `name` as a whole word in the repository's tracked and untracked files (git grep)."""
    got = _git(root, "grep", "--untracked", "-I", "-c", "-w", "-F", "-e", name, "--", ".")
    return sum(int(ln.rsplit(":", 1)[-1]) for ln in got.splitlines() if ln.rsplit(":", 1)[-1].isdigit())


def line(h: dict) -> str:
    """One hint as the agent reads it."""
    if not h.get("lines"):
        return f"{h['file']}:{h['line']} {h['what']}. {h['do'].capitalize()}."
    return f"{h['file']}:{h['line']}" + (f"-{h['end']}" if h.get("end") and h["end"] != h["line"] else "") + \
        f": {h['what']}: {h['do']}; about {h['lines']} line{'s' if h['lines'] != 1 else ''}"


def pr_line(sec: dict | None) -> str:
    """The pull request's one line: "This change could be about N lines smaller" while a hint remains; once one was
    taken, the count instead ("Could be smaller: 3 hints, 2 taken, about 31 lines removed; about 12 more could go")."""
    from .unneeded import count_line
    sec = sec or {}
    n = int(sec.get("lines") or 0)
    left = f"about {n} line{'s' if n != 1 else ''}"
    done = count_line(sec.get("count"))
    if sec.get("hints") and not n:
        what = "function" if sec["hints"][0].get("kind") == "long_function" else "file"
        return (done + ". " if done else "") + f"Consider splitting a long {what} in this change"
    if done:
        return done + (f"; {left} more could go" if sec.get("hints") else "")
    return f"This change could be about {n} line{'s' if n != 1 else ''} smaller" if sec.get("hints") else ""
