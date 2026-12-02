"""Code that does not run on the repository's servers: built or bundled output, files a server only serves to browsers,
files the repository's ignore files list, and client packages (a mobile SDK). Kinds whose harm is a server's (a call
that holds a worker, a regex that holds a request) set these aside; the rules are about files and frameworks only.

  built or bundled output   a JS file under dist/, build/, out/, .next/, a minified file, or a bundler's output header
                            (esbuild/rollup/webpack runtime helpers in the first lines)
  served to browsers        a plain JS file under public/, static/, assets/ or www/: a server serves it, browsers run it
  listed in an ignore file  a path matched by .gitignore (any level), .prettierignore or .eslintignore at the root
                            (generated or local files that a copy without git still carries)
  client package            the nearest package.json depends on react-native or expo (an app or SDK on a phone)

Reads files only; nothing of the repository runs. Results are cached per root.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

BUILT_DIR = re.compile(r"(^|/)(dist|build|out|\.next|\.nuxt|\.output|\.svelte-kit)/", re.I)
SERVED_DIR = re.compile(r"(^|/)(public|static|assets|www)/", re.I)
JS_FILE = re.compile(r"\.(m|c)?js$", re.I)
MINIFIED = re.compile(r"[.-]min\.[cm]?js$", re.I)
# the runtime helpers a bundler writes at the top of its output
BUNDLE_HEAD = re.compile(r"var __defProp\s*=\s*Object\.defineProperty|__webpack_require__|/\*{3,}/|\bSystem\.register\(|"
                         r"//# sourceMappingURL=|^\s*\(\(\)\s*=>\s*\{\s*$|^\s*!function\(\w,\w\)\{", re.M)
CLIENT_DEPS = ("react-native", "expo")
# a front-end tree: an entry point the trace finds into it is a guess across the network
FRONT_END_TREE = re.compile(r"(^|/)(frontend|front-end|web-ui|webui|webapp|client|ui|extension|chrome-extension|renderer)/", re.I)
ROOT_IGNORES = (".prettierignore", ".eslintignore")
_LOCK = threading.Lock()
_MEMO: dict = {}


def _read(p: Path, n: int = 0) -> str:
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            return fh.read(n) if n else fh.read()
    except OSError:
        return ""


def _patterns(text: str) -> list[tuple[bool, bool, bool, str]]:
    """(negated, dir_only, anchored, glob) per line of a gitignore-style file."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        neg = line.startswith("!")
        line = line[1:] if neg else line
        dir_only = line.endswith("/")
        line = line.rstrip("/")
        anchored = "/" in line
        out.append((neg, dir_only, anchored, line.lstrip("/")))
    return out


def _glob_re(glob: str) -> re.Pattern:
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        elif glob[i] == "[":
            j = glob.find("]", i)
            out, i = (out + glob[i:j + 1], j + 1) if j > i else (out + re.escape(glob[i]), i + 1)
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out + r"\Z")


def _hit(pat: tuple, rel: str) -> bool:
    _, dir_only, anchored, glob = pat
    parts = rel.split("/")
    rx = _glob_re(glob)
    # a directory pattern matches any parent directory; a file pattern matches the path or one of its parents
    for i in range(1, len(parts) + (0 if dir_only else 1)):
        c = "/".join(parts[:i])
        if rx.match(c if anchored else parts[i - 1]):
            return True
    return False


def _ignores(root: Path) -> list[tuple[str, list]]:
    """[(base dir relative to root, patterns)] of the ignore files that apply."""
    key = ("ign", str(root))
    with _LOCK:
        if key in _MEMO:
            return _MEMO[key]
    out = [("", _patterns(_read(root / name))) for name in ROOT_IGNORES if (root / name).is_file()]
    try:
        for p in root.rglob(".gitignore"):
            rel = p.relative_to(root).parent.as_posix()
            if "node_modules" in rel.split("/"):
                continue
            out.append(("" if rel == "." else rel, _patterns(_read(p))))
    except OSError:
        pass
    with _LOCK:
        _MEMO[key] = out
    return out


def ignored(root: Path, rel: str) -> bool:
    for base, pats in _ignores(Path(root)):
        if base and not rel.startswith(base + "/"):
            continue
        sub = rel[len(base) + 1:] if base else rel
        hit = False
        for pat in pats:
            if _hit(pat, sub):
                hit = not pat[0]
        if hit:
            return True
    return False


def _client_package(root: Path, rel: str) -> str:
    """The client framework the nearest package.json depends on ('' when none)."""
    p = (Path(root) / rel).parent
    top = Path(root).resolve()
    while True:
        pj = p / "package.json"
        key = ("pkg", str(pj))
        with _LOCK:
            got = _MEMO.get(key)
        if got is None:
            got = ""
            if pj.is_file():
                try:
                    doc = json.loads(_read(pj))
                except ValueError:
                    doc = {}
                deps = {}
                for k in ("dependencies", "peerDependencies"):
                    deps.update(doc.get(k) or {} if isinstance(doc, dict) else {})
                got = next((d for d in CLIENT_DEPS if d in deps), "") or "-"
            with _LOCK:
                _MEMO[key] = got
        if got and got != "-":
            return got
        if got == "-" or p.resolve() == top or p == p.parent:
            return ""
        p = p.parent


def reason(root, rel: str) -> str:
    """Why a file is not server code ('' when nothing here says so)."""
    if not rel:
        return ""
    js = bool(JS_FILE.search(rel))
    if MINIFIED.search(rel) or js and BUILT_DIR.search(rel):
        return "built or bundled output"
    if root is None:
        return ""
    root = Path(root)
    if js and BUNDLE_HEAD.search(_read(root / rel, 4096)):
        return "built or bundled output"
    if js and SERVED_DIR.search(rel):
        return "served to browsers (a static file)"
    if ignored(root, rel):
        return "listed in an ignore file (generated or local)"
    dep = _client_package(root, rel)
    if dep:
        return f"client code ({dep} app or SDK)"
    return ""
